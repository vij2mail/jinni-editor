# Applies repository settings and branch protection for jinni-editor.
# Run once from the repo root on a machine where `gh auth status` shows you logged in:
#     powershell -ExecutionPolicy Bypass -File scripts\github\apply-repo-settings.ps1
# Safe to re-run: every call sets the same state.

param([string]$Repo = "vij2mail/jinni-editor")
$ErrorActionPreference = "Stop"

function Invoke-GhJson([string]$Method, [string]$Path, [hashtable]$Body) {
    $tmp = New-TemporaryFile
    try {
        $json = $Body | ConvertTo-Json -Depth 10
        [System.IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding $false))
        gh api -X $Method $Path -H "Accept: application/vnd.github+json" --input $tmp | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "gh api $Method $Path failed" }
    } finally { Remove-Item $tmp -ErrorAction SilentlyContinue }
}

Write-Host "1/4 Merge settings: squash only, delete branches after merge, auto-merge on"
Invoke-GhJson PATCH "repos/$Repo" @{
    allow_squash_merge          = $true
    allow_merge_commit          = $false
    allow_rebase_merge          = $false
    delete_branch_on_merge      = $true
    allow_auto_merge            = $true
    allow_update_branch         = $true
    squash_merge_commit_title   = "PR_TITLE"
    squash_merge_commit_message = "PR_BODY"
    has_wiki                    = $false
    has_projects                = $false
}

Write-Host "2/4 Secret scanning + push protection"
try {
    Invoke-GhJson PATCH "repos/$Repo" @{
        security_and_analysis = @{
            secret_scanning                 = @{ status = "enabled" }
            secret_scanning_push_protection = @{ status = "enabled" }
        }
    }
} catch { Write-Warning "Secret scanning could not be set (needs a public repo or GitHub Advanced Security): $_" }

Write-Host "3/4 Dependabot alerts + security updates"
gh api -X PUT "repos/$Repo/vulnerability-alerts" | Out-Null
gh api -X PUT "repos/$Repo/automated-security-fixes" | Out-Null

Write-Host "4/4 Protect main: PR required, 'ci-ok' must pass, linear history, no force-push or delete"
Invoke-GhJson PUT "repos/$Repo/branches/main/protection" @{
    required_status_checks           = @{ strict = $true; contexts = @("ci-ok") }
    enforce_admins                   = $true
    required_pull_request_reviews    = @{
        required_approving_review_count = 0   # solo owner: you cannot approve your own PR
        dismiss_stale_reviews           = $true
        require_code_owner_reviews      = $false
    }
    restrictions                     = $null
    required_linear_history          = $true
    allow_force_pushes               = $false
    allow_deletions                  = $false
    required_conversation_resolution = $true
}

Write-Host "Done. Check: https://github.com/$Repo/settings/branches"
