"""Write JSON Schemas for every contract to contracts/schemas/ (or check them with --check)."""

import argparse
import json
import sys
from pathlib import Path

from pydantic import BaseModel

from shree_contracts import (
    AsrTranscript,
    AudioSegments,
    CardDrawingReview,
    EditDecisions,
    Edl,
    EffectsPlan,
    JobArgs,
    JobEvent,
    Manifest,
    MediaProbe,
    OrchestrationDoc,
    Pauses,
    PhaseManifest,
    Plan,
    QcReport,
    ReviewDoc,
    RunDoc,
    Sections,
    Sentences,
    UploadDoc,
    VideoDoc,
    Words,
)

MODELS: dict[str, type[BaseModel]] = {
    "manifest": Manifest,
    "plan": Plan,
    "effects-plan": EffectsPlan,
    "edl": Edl,
    "decisions": EditDecisions,
    "analysis-asr": AsrTranscript,
    "analysis-pauses": Pauses,
    "analysis-words": Words,
    "analysis-sentences": Sentences,
    "analysis-sections": Sections,
    "analysis-audio-segments": AudioSegments,
    "analysis-probe": MediaProbe,
    "job-args": JobArgs,
    "job-event": JobEvent,
    "phase-manifest": PhaseManifest,
    "video-doc": VideoDoc,
    "orchestration-doc": OrchestrationDoc,
    "run-doc": RunDoc,
    "upload-doc": UploadDoc,
    "qc-report": QcReport,
    "review-doc": ReviewDoc,
    "card-drawing-review": CardDrawingReview,
}
OUT = Path(__file__).resolve().parent.parent / "schemas"


def render(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail if the files on disk are out of date")
    args = ap.parse_args(argv)
    stale = []
    OUT.mkdir(exist_ok=True)
    for name, model in MODELS.items():
        path = OUT / f"{name}.schema.json"
        text = render(model)
        if path.exists() and path.read_text(encoding="utf-8") == text:
            continue
        if args.check:
            stale.append(path.name)
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.name}")
    if stale:
        print("Out-of-date schemas: " + ", ".join(stale))
        print("Run: uv run python -m shree_contracts.export")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
