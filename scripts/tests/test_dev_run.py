"""scripts/dev/dev_run.py: DEV-only, create-only, and the fixed decisions file matches the approved edit."""

import importlib.util
import json
from pathlib import Path

import pytest
from shree_contracts import EditDecisions, JobArgs, JobName, Manifest, Phase, PhaseManifest
from shree_jobs import library
from shree_jobs.runtime import LocalStorage
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import sha256_file

ROOT = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location("dev_run", ROOT / "scripts/dev/dev_run.py")
assert _spec and _spec.loader
dev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dev)

GEMINI = "fd8bc9bdad744be4b90b29f5220e784a"
APPROVED = json.loads(
    (ROOT / f"contracts/tests/fixtures/{GEMINI}/effects-plan_v3.json").read_text(encoding="utf-8")
)
DECISIONS = EditDecisions.model_validate_json(
    (dev.DECISIONS_DIR / f"{GEMINI}.json").read_text(encoding="utf-8")
)


def test_only_dev_is_ever_targeted() -> None:
    assert dev.PROJECT == "jinni-editor-dev"
    for job in dev.PHASES:
        a = dev.job_args(job, GEMINI, "dev-run-01")
        assert a.work_prefix == f"gs://jinni-editor-dev-shree-work/{GEMINI}/dev-run-01"
        cmd = dev.execute_command(job, GEMINI, "dev-run-01")
        assert cmd[cmd.index("--project") + 1] == "jinni-editor-dev" and "prd" not in " ".join(cmd)
        raw = cmd[-1].split("SHREE_JOB_ARGS=", 1)[1]
        assert cmd[-1].startswith("--update-env-vars=^@^") and JobArgs.model_validate_json(raw) == a
    assert (
        dev.job_args(JobName.INTAKE, GEMINI, "r00001").manifest_uri
        == f"gs://jinni-editor-dev-shree-raw/{GEMINI}/manifest.json"
    )


def test_fixed_decisions_follow_the_approved_gemini_edit() -> None:
    assert (
        DECISIONS.sourceSha256
        == json.loads((ROOT / f"contracts/tests/fixtures/{GEMINI}/manifest.json").read_text())["sourceSha256"]
    )
    # narration-synchronized B-roll: the same phrase starts and sentence ends as the approved edit
    assert [(b.phrase_start, b.sentence_end) for b in DECISIONS.broll] == [
        (b["source_start"], b["sentence_end"]) for b in APPROVED["broll"]
    ]
    for b, a in zip(DECISIONS.broll, APPROVED["broll"], strict=True):
        parts = a["library_file"].replace("\\", "/").split("/")
        assert b.clip == library.broll_object(parts[-3], parts[-2], parts[-1])  # library naming rule
        assert b.clip_duration <= 6.041667  # the clips are 6.04 s; never ask for more than exists
    cards = [g for g in APPROVED["graphics"] if g["type"] == "info_card"]
    assert [(c.start, c.title, c.lines) for c in DECISIONS.cards] == [
        (c["source_start"], c["text"]["title"], c["text"]["lines"]) for c in cards
    ]
    drawing = [
        (s["start"], s["end"])
        for s in APPROVED["protected_sections"]
        if "draw" in s["label"] or "shuffl" in s["label"]
    ]
    assert [(d.start, d.end) for d in DECISIONS.card_drawing] == drawing
    assert (
        DECISIONS.retakes == [] and DECISIONS.sign_panel is not None and DECISIONS.sign_panel.sign == "gemini"
    )


def test_seed_decisions_is_create_only_and_needs_the_library(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    f = dev.DECISIONS_DIR / f"{GEMINI}.json"
    with pytest.raises(SystemExit, match="not in the library"):
        dev.seed_decisions(s, GEMINI, "dev-run-01", f)
    for b in DECISIONS.broll:
        if s.stat(f"{dev.LIBRARY}/{b.clip}") is None:
            s.write_bytes(f"{dev.LIBRARY}/{b.clip}", b"clip")
    dev.seed_decisions(s, GEMINI, "dev-run-01", f)
    args = dev.job_args(JobName.ASSETS, GEMINI, "dev-run-01")
    m = PhaseManifest.model_validate_json(s.read_bytes(manifest_uri(args, 0, Phase.DECISIONS)))
    (out,) = m.outputs
    assert out.uri.endswith("/4-decisions/attempt-manual/decisions.json") and out.sha256 == sha256_file(f)
    with pytest.raises(FileExistsError):  # never overwritten
        dev.seed_decisions(s, GEMINI, "dev-run-01", f)
    with pytest.raises(SystemExit, match="is for video"):
        dev.seed_decisions(s, "806f84b81b9a403ba2d08a430cd56f2c", "dev-run-01", f)


def test_upload_raw_checks_the_original_and_writes_the_manifest_last(tmp_path: Path) -> None:
    ws = tmp_path / "Workshop"
    proxies, queue = ws / "Oprations/Proxies" / GEMINI, ws / "Oprations/Queue"
    proxies.mkdir(parents=True)
    queue.mkdir(parents=True)
    m = json.loads((ROOT / f"contracts/tests/fixtures/{GEMINI}/manifest.json").read_text())
    (queue / m["sourceFile"]).write_bytes(b"original")
    (proxies / "proxy.mp4").write_bytes(b"proxy")
    m |= {"sourceBytes": 8, "sourceSha256": sha256_file(queue / m["sourceFile"])}
    (proxies / "manifest.json").write_text(json.dumps(m))
    s = LocalStorage(tmp_path / "gcs")
    dev.upload_raw(s, GEMINI, ws)
    names = sorted(u.rsplit("/", 1)[-1] for u in s.list(f"{dev.RAW}/{GEMINI}/"))
    assert names == sorted([m["sourceFile"], "proxy.mp4", "manifest.json"])
    Manifest.model_validate_json(s.read_bytes(f"{dev.RAW}/{GEMINI}/manifest.json"))
    dev.upload_raw(s, GEMINI, ws)  # second run keeps what is there

    (queue / m["sourceFile"]).write_bytes(b"changed!")
    with pytest.raises(SystemExit, match="does not match"):
        dev.upload_raw(LocalStorage(tmp_path / "gcs2"), GEMINI, ws)
