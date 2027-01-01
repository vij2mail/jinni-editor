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
        url, body = dev.run_request(job, GEMINI, "dev-run-01")
        assert (
            url
            == f"https://run.googleapis.com/v2/projects/jinni-editor-dev/locations/us-central1/jobs/{job.value}-job:run"
        )
        (env,) = body["overrides"]["containerOverrides"][0]["env"]
        assert env["name"] == "SHREE_JOB_ARGS" and JobArgs.model_validate_json(env["value"]) == a
        assert "taskCount" not in body["overrides"]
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
    dev.seed_decisions(s, GEMINI, "dev-run-01", f)  # a re-run with the same file: kept, nothing written
    other = tmp_path / "other.json"
    other.write_text(DECISIONS.model_copy(update={"subscribe_at": 1.0}).model_dump_json(), encoding="utf-8")
    with pytest.raises(SystemExit, match="already has different decisions"):  # never overwritten
        dev.seed_decisions(s, GEMINI, "dev-run-01", other)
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


class FakeResponse:
    def __init__(self, data: dict, status: int = 200) -> None:
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self) -> dict:
        return self._data

    def raise_for_status(self) -> None:
        assert self.status_code == 200


class FakeSession:
    """Cloud Run Admin API: jobs:run returns an operation; polling it ends with the Execution."""

    def __init__(self, final: dict) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.polls = 0
        self.final = final

    def post(self, url: str, json: dict, timeout: float) -> FakeResponse:
        self.posts.append((url, json))
        return FakeResponse(
            {"name": "projects/p/locations/l/operations/op1", "metadata": {"name": "x/executions/e1"}}
        )

    def get(self, url: str, timeout: float) -> FakeResponse:
        self.polls += 1
        return FakeResponse(
            {"name": "op1", "done": self.polls >= 2, **(self.final if self.polls >= 2 else {})}
        )


def test_execute_uses_the_api_and_waits_without_a_shell() -> None:
    # Windows: gcloud is a .cmd and cmd.exe mangled the JSON; the API takes it as plain data
    s = FakeSession({"response": {"succeededCount": 1, "failedCount": 0}})
    assert dev.execute(JobName.ASSETS, GEMINI, "r00001", session=s, sleep=lambda t: None) == 0
    ((_, body),) = s.posts
    raw = body["overrides"]["containerOverrides"][0]["env"][0]["value"]
    assert '"' in raw and "," in raw  # quotes and commas reach Cloud Run untouched
    assert s.polls == 2
    failed = FakeSession({"error": {"message": "Task failed"}})
    assert dev.execute(JobName.ASSETS, GEMINI, "r00001", session=failed, sleep=lambda t: None) == 1
    s4 = FakeSession({"response": {"succeededCount": 4, "failedCount": 0}})
    assert dev.execute(JobName.ASSETS, GEMINI, "r00001", tasks=4, session=s4, sleep=lambda t: None) == 0
    assert s4.posts[0][1]["overrides"]["taskCount"] == 4


def _approved_as_package(s: LocalStorage, run: str) -> dict:
    """Write the approved Gemini edit as if assets-job had produced it (library names for clips)."""
    fix = ROOT / f"contracts/tests/fixtures/{GEMINI}"
    eff = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    for b in eff["broll"]:
        parts = b["library_file"].replace("\\", "/").split("/")
        b["library_file"] = library.broll_object(parts[-3], parts[-2], parts[-1])
    args = dev.job_args(JobName.ASSETS, GEMINI, run)
    files = {
        "effects-plan.json": json.dumps(eff),
        "plan.json": (fix / "plan_v3.json").read_text(encoding="utf-8"),
        "validation.json": json.dumps({"files": ["assets/x.webm"], "skipped_broll": []}),
        "subtitles.srt": "".join(
            f"{i + 1}\n00:{(20 + i) // 60:02d}:{(20 + i) % 60:02d},000 --> "
            f"00:{(21 + i) // 60:02d}:{(21 + i) % 60:02d},000\nx\n\n"
            for i in range(350)
        ),
    }
    outs = []
    for name, text in files.items():
        info = s.write_bytes(f"{args.work_prefix}/5-assets/attempt-1.0/{name}", text.encode())
        outs.append({"uri": info.uri, "sha256": info.sha256, "bytes": info.bytes})
    m = PhaseManifest(
        video_id=GEMINI,
        run_id=run,
        phase=Phase.ASSETS,
        job=JobName.ASSETS,
        attempt="1.0",
        outputs=outs,
        seconds=1,
        finished_at="2026-12-23T00:00:00Z",
    )
    s.write_bytes(manifest_uri(args, 0, Phase.ASSETS), m.model_dump_json().encode())
    return eff


def test_validate_assets_passes_the_approved_edit(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path / "gcs")
    _approved_as_package(s, "dev-gemini-01")
    no_acceptances = tmp_path / "no-acceptances"
    assert dev.validate_assets(s, GEMINI, "dev-gemini-01", out_dir=tmp_path, accepted_dir=no_acceptances) == 0
    report = json.loads((tmp_path / f"assets-validation-{GEMINI}-dev-gemini-01.json").read_text())
    assert report["result"] == "PASS" and len(report["checks"]) >= 15


def test_validate_assets_fails_b_roll_past_its_sentence(tmp_path: Path) -> None:
    from shree_jobs.compare import compare, verdict

    fix = ROOT / f"contracts/tests/fixtures/{GEMINI}"
    gold = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    plan = json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))
    ours = json.loads(json.dumps(gold))
    for b in ours["broll"]:
        parts = b["library_file"].replace("\\", "/").split("/")
        b["library_file"] = library.broll_object(parts[-3], parts[-2], parts[-1])
    ours["broll"][0]["source_end"] = ours["broll"][0]["sentence_end"] + 0.5
    ours["graphics"][0]["source_start"] = 1.0  # a card over the intro
    checks = {
        c.name: c
        for c in compare(
            ours, plan, gold, plan, srt=" --> " * 350, validation={"files": ["a"], "skipped_broll": []}
        )
    }
    assert checks["B-roll never runs past its sentence"].status == "FAIL"
    assert checks["nothing over effect-free sections"].status == "FAIL"
    assert verdict(list(checks.values())) == "FAIL"


def test_render_runs_its_stages_in_order(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path / "gcs")
    eff = _approved_as_package(s, "dev-gemini-01")
    assert dev.render_stages(s, GEMINI, "dev-gemini-01") == ["shimmer", None]  # approved v3: no pro section
    calls: list[tuple[int, str | None]] = []

    def fake_execute(job: JobName, video: str, run: str, *, tasks: int, stage: str | None) -> int:
        calls.append((tasks, stage))
        return 0

    dev.execute, real = fake_execute, dev.execute
    try:
        assert dev.render_all(s, GEMINI, "dev-gemini-01", 8) == 0
    finally:
        dev.execute = real
    assert calls == [(8, "shimmer"), (1, None)]
    assert eff["beauty"]["preset"] == "Shimmer"
    url, body = dev.run_request(JobName.RENDER, GEMINI, "r00001", tasks=8, stage="shimmer")
    a = JobArgs.model_validate_json(body["overrides"]["containerOverrides"][0]["env"][0]["value"])
    assert url.endswith("/jobs/render-job:run") and (a.task_count, a.stage, a.phase) == (
        8,
        "shimmer",
        Phase.RENDER,
    )
    assert body["overrides"]["taskCount"] == 8


def _cards(eff: dict) -> list[dict]:
    return [g for g in eff["graphics"] if g["type"] == "info_card"]


def test_card_width_is_checked_on_its_own_and_placement_stays_exact() -> None:
    from shree_jobs.compare import compare

    fix = ROOT / f"contracts/tests/fixtures/{GEMINI}"
    gold = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    plan = json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))

    def checks_for(edit) -> dict:  # type: ignore[no-untyped-def]
        ours = json.loads(json.dumps(gold))
        for b in ours["broll"]:
            parts = b["library_file"].replace("\\", "/").split("/")
            b["library_file"] = library.broll_object(parts[-3], parts[-2], parts[-1])
        edit(_cards(ours))
        return {
            c.name: c
            for c in compare(
                ours, plan, gold, plan, srt=" --> " * 350, validation={"files": ["a"], "skipped_broll": []}
            )
        }

    def dev_gemini_01(cards: list[dict]) -> None:  # what the DEV run measured: +1, +1, +5 px, right-anchored
        for c in cards:
            d = {"OVERALL ENERGY 2027": 1, "LOVE • IN CONTACT": 1, "NO CONTACT • OUTCOME": 5}.get(
                c["text"]["title"], 0
            )
            c["width"] += d
            c["x"] -= d

    c = checks_for(dev_gemini_01)
    assert c["info card anchoring and length"].status == "PASS"
    assert (
        c["info card width"].status == "WARN" and "NO CONTACT • OUTCOME +5 px" in c["info card width"].detail
    )

    def too_wide(cards: list[dict]) -> None:
        cards[0]["width"] += 6
        cards[0]["x"] -= 6

    assert checks_for(too_wide)["info card width"].status == "FAIL"

    def two_off(cards: list[dict]) -> None:  # the standard allows only one card beyond 1 px
        for c in cards[:2]:
            c["width"] += 3
            c["x"] -= 3

    assert checks_for(two_off)["info card width"].status == "FAIL"

    def moved(cards: list[dict]) -> None:  # same width, but no longer anchored at the right edge
        cards[1]["x"] -= 4

    assert checks_for(moved)["info card anchoring and length"].status == "FAIL"

    def shorter(cards: list[dict]) -> None:
        cards[2]["duration"] -= 1 / 30

    assert checks_for(shorter)["info card anchoring and length"].status == "FAIL"
    assert checks_for(lambda cards: None)["info card width"].status == "PASS"


def test_fork_run_reuses_finished_phases_without_copying(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path / "gcs")
    src = dev.job_args(JobName.ASSETS, GEMINI, "dev-gemini-01")
    for phase in (Phase.INTAKE, Phase.ANALYSIS):
        info = s.write_bytes(f"{src.work_prefix}/{phase.value}/attempt-1.0/x.json", b"{}")
        m = PhaseManifest(
            video_id=GEMINI,
            run_id="dev-gemini-01",
            phase=phase,
            job=JobName.ANALYZE,
            attempt="1.0",
            outputs=[{"uri": info.uri, "sha256": info.sha256, "bytes": 2}],
            seconds=60,
            cost_usd=0.5,
            finished_at="2026-12-22T00:00:00Z",
        )
        s.write_bytes(manifest_uri(src, 0, phase), m.model_dump_json().encode())
    before = sorted(s.list(f"{src.work_prefix}/"))

    dev.fork_run(s, GEMINI, "dev-gemini-01", "dev-gemini-02")
    dst = dev.job_args(JobName.ASSETS, GEMINI, "dev-gemini-02")
    for phase in (Phase.INTAKE, Phase.ANALYSIS):
        m = PhaseManifest.model_validate_json(s.read_bytes(manifest_uri(dst, 0, phase)))
        assert m.run_id == "dev-gemini-02" and m.attempt == "fork:dev-gemini-01:1.0" and m.cost_usd == 0
        assert m.outputs[0].uri.startswith(f"{src.work_prefix}/")  # the same immutable file, not a copy
    assert sorted(s.list(f"{src.work_prefix}/")) == before  # the source run is untouched
    assert s.list(f"{dst.work_prefix}/") == sorted(
        manifest_uri(dst, 0, p) for p in (Phase.INTAKE, Phase.ANALYSIS)
    )
    with pytest.raises(FileExistsError):  # never overwritten
        dev.fork_run(s, GEMINI, "dev-gemini-01", "dev-gemini-02")
    dev.fork_run(s, GEMINI, "dev-gemini-01", "dev-gemini-03", Phase.INTAKE)
    assert (
        s.stat(manifest_uri(dev.job_args(JobName.ASSETS, GEMINI, "dev-gemini-03"), 0, Phase.ANALYSIS)) is None
    )
    with pytest.raises(SystemExit):
        dev.fork_run(s, GEMINI, "dev-gemini-01", "dev-gemini-01")


def test_validate_assets_applies_the_reviewed_acceptances(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path / "gcs")
    eff = _approved_as_package(s, "dev-gemini-01")
    # the golden package itself: every acceptance is stale -> WARN, never hidden, exit 0
    assert dev.validate_assets(s, GEMINI, "dev-gemini-01", out_dir=tmp_path) == 0
    report = json.loads((tmp_path / f"assets-validation-{GEMINI}-dev-gemini-01.json").read_text())
    assert report["result"] == "WARN" and report["accepted"] == []
    assert report["accepted_differences_file"].endswith(f"evals/accepted_differences/{GEMINI}.json")
    # without the file: plain PASS
    assert (
        dev.validate_assets(s, GEMINI, "dev-gemini-01", out_dir=tmp_path, accepted_dir=tmp_path / "none") == 0
    )
    report = json.loads((tmp_path / f"assets-validation-{GEMINI}-dev-gemini-01.json").read_text())
    assert report["result"] == "PASS" and eff["beauty"]["preset"] == "Shimmer"


LEO = "7836eb1bcdda48f0b6f21f6586be4b3d"
#: real lengths of the Claude-source clips the Leo decisions use (ffprobe on the Workshop files)
CLIP_SECONDS = {
    "new-job-good-package-increment": 5.0,
    "friends-smiling-and-walking": 5.0,
    "two-hearts-joining": 6.0,
}


def test_leo_decisions_are_its_own_and_follow_the_library() -> None:
    leo = EditDecisions.model_validate_json((dev.DECISIONS_DIR / f"{LEO}.json").read_text(encoding="utf-8"))
    assert leo.videoId == LEO
    assert (
        leo.sourceSha256 == "657e8a4faaeb076f3d4f2dbd80da6c239fd15b4bbe626ef6ad76fa26267f75ab"
    )  # Leo probe.json
    # nothing reused from Gemini's decisions: no shared moment, card or B-roll phrase
    assert not {b.phrase_start for b in leo.broll} & {b.phrase_start for b in DECISIONS.broll}
    assert not {c.start for c in leo.cards} & {c.start for c in DECISIONS.cards}
    assert leo.sign_panel is not None and leo.sign_panel.sign == "leo"
    clips = [b.clip for b in leo.broll]
    assert len(set(clips)) == len(clips)  # no clip shown twice
    for b in leo.broll:
        emotion, name = b.clip.split("/")[1:]
        assert b.clip.startswith("broll/") and emotion == b.emotion and emotion in library.EMOTIONS.values()
        assert name.startswith("claude-") and name == library.slug(name.rsplit(".", 1)[0]) + ".mp4"
        assert b.clip_duration <= CLIP_SECONDS.get(name[len("claude-") : -4], 6.042)  # never more than exists
        assert b.sentence_end - b.phrase_start >= 2.0  # long enough to be placed
    # B-roll and cards never inside the protected card-drawing spans' opening or the end card
    reading_end = 832.6333
    for t in [b.phrase_start for b in leo.broll] + [c.start for c in leo.cards]:
        assert 15.8333 < t < reading_end
    starts = [c.start for c in leo.cards]
    for c, nxt in zip(leo.cards, starts[1:], strict=False):
        assert c.start + (c.duration or 10) <= nxt + 1e-6  # cards one after another, never stacked
    assert leo.subscribe_at is not None and leo.subscribe_at + 9.5 <= reading_end  # off before the end card


def test_validate_fresh_checks_a_package_with_its_own_decisions_and_analysis(tmp_path: Path) -> None:
    from shree_contracts.analysis import Pause, Pauses, Word, Words, WordSource

    s = LocalStorage(tmp_path / "gcs")
    eff = _approved_as_package(s, "dev-fresh-01")
    args = dev.job_args(JobName.ASSETS, GEMINI, "dev-fresh-01")
    ids = {"videoId": GEMINI, "sourceSha256": DECISIONS.sourceSha256}
    files = {
        Phase.DECISIONS: {"decisions.json": DECISIONS.model_dump_json()},
        Phase.ANALYSIS: {
            "words.json": Words(
                **ids,
                asr="fake:1",
                aligner="test",
                words=[Word(text="x", start=20.0, end=20.4, source=WordSource.WHISPER)],
            ).model_dump_json(),
            "pauses.json": Pauses(**ids, pauses=[Pause(start=0.0, end=0.5)]).model_dump_json(),
        },
    }
    for phase, named in files.items():
        outs = []
        for name, text in named.items():
            info = s.write_bytes(f"{args.work_prefix}/{phase.value}/attempt-1.0/{name}", text.encode())
            outs.append({"uri": info.uri, "sha256": info.sha256, "bytes": info.bytes})
        m = PhaseManifest(
            video_id=GEMINI, run_id="dev-fresh-01", phase=phase, job=JobName.ASSETS, attempt="1.0",
            outputs=outs, seconds=1, finished_at="2026-12-23T00:00:00Z",
        )  # fmt: skip
        s.write_bytes(manifest_uri(args, 0, phase), m.model_dump_json().encode())
    assert "pro" not in eff  # the approved v3 package: no cameras, so no pauses are needed
    assert dev.validate_fresh(s, GEMINI, "dev-fresh-01", out_dir=tmp_path) == 0
    report = json.loads(
        (tmp_path / f"fresh-validation-{GEMINI}-dev-fresh-01.json").read_text(encoding="utf-8")
    )
    assert report["result"] in ("PASS", "WARN") and len(report["checks"]) >= 18


def test_output_survives_a_cp1252_console(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    dev._utf8_output()
    print("SINGH • LEO नमस्ते")
    sys.stdout.flush()
    assert raw.getvalue().decode("utf-8").strip() == "SINGH • LEO नमस्ते"


TAURUS = "0e16025fe5c1472690cf997db3e40bb6"


VIRGO = "50438455cd25495ebbaa22239500c9d6"
#: per recording: source SHA-256 (probe.json), sign, end-card start (sections.json)
FRESH = {
    TAURUS: ("528687820f901c353f53cbc74d0563993a11a8fc477c29754f973861d3a81f7e", "taurus", 30985 / 30),
    VIRGO: ("513b7c712d31968706abff5267be2e9308174ed63c9c6a4c6e665d8daaf5e101", "virgo", 27222 / 30),
}


@pytest.mark.parametrize("video", [TAURUS, VIRGO])
def test_fresh_decisions_are_their_own_and_follow_the_policy(video: str) -> None:
    sha, sign, end_card = FRESH[video]
    t = EditDecisions.model_validate_json((dev.DECISIONS_DIR / f"{video}.json").read_text(encoding="utf-8"))
    assert t.videoId == video and t.sourceSha256 == sha
    assert t.sign_panel is not None and t.sign_panel.sign == sign
    # B-roll never over card drawing/handling
    assert not [
        b for b in t.broll for c in t.card_drawing if b.phrase_start < c.end and c.start < b.sentence_end
    ]
    others = [EditDecisions.model_validate_json((dev.DECISIONS_DIR / f"{v}.json").read_text(encoding="utf-8"))
              for v in (GEMINI, LEO, TAURUS, VIRGO) if v != video]  # fmt: skip
    assert not {b.phrase_start for b in t.broll} & {b.phrase_start for o in others for b in o.broll}
    clips = [b.clip for b in t.broll]
    assert len(set(clips)) == len(clips)
    seconds = {**CLIP_SECONDS, "relaxed-about-money-investments": 5.0}
    for b in t.broll:
        emotion, name = b.clip.split("/")[1:]
        assert emotion == b.emotion and name.startswith("claude-")
        assert b.clip_duration <= seconds.get(name[len("claude-") : -4], 6.042)
        assert b.sentence_end - b.phrase_start >= 2.0
    for c, nxt in zip(t.cards, [c.start for c in t.cards][1:], strict=False):
        assert c.start + (c.duration or 10) <= nxt + 1e-6
    assert t.subscribe_at is not None and t.subscribe_at + 9.5 <= end_card


def test_seed_decisions_takes_the_newest_confirmed_card_drawing_review(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from shree_contracts import CardDrawingReview, EditDecisions
    from shree_orchestrator.card_drawing import MemoryCardDrawingReviews

    s = LocalStorage(tmp_path)
    for b in DECISIONS.broll:
        s.write_bytes(f"{dev.LIBRARY}/{b.clip}", b"clip")
    rec = CardDrawingReview(
        review_id="dev-run-02.20261231T100000000000Z.card-drawing", video_id=GEMINI, run_id="dev-run-02",
        source_sha256=DECISIONS.sourceSha256, spans=[{"start": 100.0, "end": 110.0, "reason": "pull"}],
        reading_start=15.833, reading_end=853.033, source="manual", confirmed=True,
        reviewer="owner@example.com", notes="checked", at=datetime(2026, 12, 31, 10, tzinfo=UTC),
    )  # fmt: skip
    f = dev.DECISIONS_DIR / f"{GEMINI}.json"
    dev.seed_decisions(s, GEMINI, "dev-run-02", f, MemoryCardDrawingReviews([rec]))
    args = dev.job_args(JobName.ASSETS, GEMINI, "dev-run-02")
    m = PhaseManifest.model_validate_json(s.read_bytes(manifest_uri(args, 0, Phase.DECISIONS)))
    committed = EditDecisions.model_validate_json(s.read_bytes(m.outputs[0].uri))
    assert [(c.start, c.end) for c in committed.card_drawing] == [(100.0, 110.0)]
    assert committed.card_drawing_review == rec.review_id and committed.card_drawing_confirmed
    assert committed.broll == DECISIONS.broll and committed.cards == DECISIONS.cards  # the rest: the file's
    dev.seed_decisions(
        s, GEMINI, "dev-run-02", f, MemoryCardDrawingReviews([rec])
    )  # re-run: same bytes, kept
    # no review: the file's own bytes, exactly as before
    dev.seed_decisions(s, GEMINI, "dev-run-03", f, MemoryCardDrawingReviews([]))
    m3 = PhaseManifest.model_validate_json(
        s.read_bytes(manifest_uri(dev.job_args(JobName.ASSETS, GEMINI, "dev-run-03"), 0, Phase.DECISIONS))
    )
    assert m3.outputs[0].sha256 == sha256_file(f)


def test_seed_decisions_for_a_cloud_run_defaults_to_unverified(tmp_path: Path) -> None:
    """Owner decision Dec 31, 2026 (19:54): a cloud run's card drawing is confirmed only by a review or by the
    file stating "card_drawing_status": "confirmed"; a laptop run keeps the file's bytes as before."""
    from shree_contracts import EditDecisions
    from shree_orchestrator.card_drawing import MemoryCardDrawingReviews

    s = LocalStorage(tmp_path)
    for b in DECISIONS.broll:
        s.write_bytes(f"{dev.LIBRARY}/{b.clip}", b"clip")
    f = dev.DECISIONS_DIR / f"{GEMINI}.json"

    def committed(run: str) -> tuple[bytes, EditDecisions]:
        m = PhaseManifest.model_validate_json(
            s.read_bytes(manifest_uri(dev.job_args(JobName.ASSETS, GEMINI, run), 0, Phase.DECISIONS))
        )
        data = s.read_bytes(m.outputs[0].uri)
        return data, EditDecisions.model_validate_json(data)

    dev.seed_decisions(s, GEMINI, "dev-cloud-01", f, MemoryCardDrawingReviews([]), cloud=True)
    _, d = committed("dev-cloud-01")
    assert d.card_drawing_status == "unverified" and d.card_drawing == DECISIONS.card_drawing
    dev.seed_decisions(s, GEMINI, "dev-laptop-01", f, MemoryCardDrawingReviews([]))
    assert committed("dev-laptop-01")[0] == f.read_bytes()  # byte for byte, as before
    marked = tmp_path / "marked.json"
    text = f.read_text(encoding="utf-8").rstrip()
    marked.write_text(text[:-1].rstrip() + ',\n  "card_drawing_status": "confirmed"\n}\n', encoding="utf-8")
    dev.seed_decisions(s, GEMINI, "dev-cloud-02", marked, MemoryCardDrawingReviews([]), cloud=True)
    data, d = committed("dev-cloud-02")
    assert d.card_drawing_confirmed and data == marked.read_bytes()  # the person's mark is kept in the file
