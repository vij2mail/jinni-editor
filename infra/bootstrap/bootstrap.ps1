# One-time GCP bootstrap for jinni-editor (M0-07). Run from the repo root on your laptop:
#     powershell -ExecutionPolicy Bypass -File infra\bootstrap\bootstrap.ps1
#
# Needs: gcloud signed in as a project Owner (`gcloud auth login`). Safe to re-run: every step
# checks first and only creates what is missing. Per project it:
#   1. enables the APIs Terraform and Workload Identity Federation need
#   2. creates the Terraform state bucket <project>-tfstate (versioned, private, us-central1)
#   3. creates Workload Identity pool "github" + provider "jinni-editor", trusting ONLY GitHub
#      repository id 1505127248 (vij2mail/jinni-editor; a renamed or re-created repo is not trusted),
#      and only for pull_request runs or runs on refs/heads/main
#   4. creates service account jinni-ci-plan, read-only: Viewer + Security Reviewer, and Object
#      Viewer on the state bucket (CI plans with -lock=false, so it never writes state or locks)
# Nothing here can create, change or delete your app resources; `terraform apply` stays on your laptop.

param(
    [string[]]$Projects = @("jinni-editor-dev", "jinni-editor-prd"),
    [string]$Region = "us-central1",
    [string]$RepoId = "1505127248",
    [string]$Repo = "vij2mail/jinni-editor"
)
$ErrorActionPreference = "Continue"   # gcloud writes progress to stderr; check exit codes instead

function Invoke-Gcloud {
    & gcloud @args
    if ($LASTEXITCODE -ne 0) { throw "gcloud $($args -join ' ') failed (exit $LASTEXITCODE)" }
}
function Test-Gcloud {
    & gcloud @args *> $null
    return ($LASTEXITCODE -eq 0)
}

$apis = @(
    "cloudresourcemanager.googleapis.com", "serviceusage.googleapis.com", "iam.googleapis.com",
    "iamcredentials.googleapis.com", "sts.googleapis.com", "storage.googleapis.com"
)
$pool = "github"
$provider = "jinni-editor"
$saName = "jinni-ci-plan"
$summary = @()

foreach ($p in $Projects) {
    Write-Host ""
    Write-Host "=== $p ===" -ForegroundColor Cyan
    $num = (& gcloud projects describe $p --format="value(projectNumber)")
    if ($LASTEXITCODE -ne 0 -or -not $num) { throw "Cannot read project $p. Is the id right and are you signed in?" }

    Write-Host "1/4 Enabling APIs"
    Invoke-Gcloud services enable @apis --project $p

    $bucket = "gs://$p-tfstate"
    Write-Host "2/4 State bucket $bucket"
    if (-not (Test-Gcloud storage buckets describe $bucket --project $p)) {
        Invoke-Gcloud storage buckets create $bucket --project $p --location $Region `
            --uniform-bucket-level-access --public-access-prevention
    }
    Invoke-Gcloud storage buckets update $bucket --versioning --quiet

    Write-Host "3/4 Workload Identity pool '$pool' and provider '$provider'"
    if (-not (Test-Gcloud iam workload-identity-pools describe $pool --location global --project $p)) {
        Invoke-Gcloud iam workload-identity-pools create $pool --location global --project $p `
            --display-name "GitHub Actions"
    }
    $mapping = "google.subject=assertion.sub,attribute.repository=assertion.repository," +
        "attribute.repository_id=assertion.repository_id,attribute.ref=assertion.ref," +
        "attribute.event_name=assertion.event_name"
    # Contains spaces, so PowerShell quotes it and cmd (gcloud.cmd) leaves && and || alone.
    $condition = "assertion.repository_id=='$RepoId' && " +
        "(assertion.event_name=='pull_request' || assertion.ref=='refs/heads/main')"
    $providerArgs = @("--location", "global", "--project", $p, "--workload-identity-pool", $pool,
        "--attribute-mapping", $mapping, "--attribute-condition", $condition)
    if (Test-Gcloud iam workload-identity-pools providers describe $provider --workload-identity-pool $pool --location global --project $p) {
        Invoke-Gcloud iam workload-identity-pools providers update-oidc $provider @providerArgs
    } else {
        Invoke-Gcloud iam workload-identity-pools providers create-oidc $provider @providerArgs `
            --issuer-uri "https://token.actions.githubusercontent.com" --display-name "jinni-editor repo"
    }

    $sa = "$saName@$p.iam.gserviceaccount.com"
    Write-Host "4/4 Service account $sa"
    if (-not (Test-Gcloud iam service-accounts describe $sa --project $p)) {
        Invoke-Gcloud iam service-accounts create $saName --project $p `
            --display-name "jinni-editor CI (terraform plan, read-only)"
        Start-Sleep -Seconds 10   # new service accounts take a moment to be visible to IAM
    }
    foreach ($role in @("roles/viewer", "roles/iam.securityReviewer")) {
        Invoke-Gcloud projects add-iam-policy-binding $p --member "serviceAccount:$sa" --role $role `
            --condition None --quiet --format none
    }
    Invoke-Gcloud storage buckets add-iam-policy-binding $bucket --member "serviceAccount:$sa" `
        --role "roles/storage.objectViewer" --format none
    # Earlier versions of this script granted objectAdmin; take it away if it is there.
    if (Test-Gcloud storage buckets remove-iam-policy-binding $bucket --member "serviceAccount:$sa" `
            --role "roles/storage.objectAdmin" --format none) {
        Write-Host "    removed old objectAdmin binding on $bucket"
    }
    $principal = "principalSet://iam.googleapis.com/projects/$num/locations/global/workloadIdentityPools/$pool/attribute.repository_id/$RepoId"
    Invoke-Gcloud iam service-accounts add-iam-policy-binding $sa --project $p `
        --role "roles/iam.workloadIdentityUser" --member $principal --format none

    $summary += [pscustomobject]@{
        Project  = $p
        Number   = $num
        Bucket   = $bucket
        Provider = "projects/$num/locations/global/workloadIdentityPools/$pool/providers/$provider"
        CiSa     = $sa
    }
}

Write-Host ""
Write-Host "Done. Paste this back to Claude:" -ForegroundColor Green
$summary | Format-List
