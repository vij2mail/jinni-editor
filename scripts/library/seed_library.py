"""Seed shree-library from the laptop Workshop folder (M4-04). DEV only for now.

    plan    list what would be uploaded, run every check, write library-plan.json (no cloud calls)
    upload  the same checks, then upload create-only (if-generation-match 0); an object that already
            exists with the same SHA-256 is kept, a different one is a conflict and is never replaced

Layout and names follow shree_jobs.library (approved Dec 2026):

    presets/<Name>.json             Workshop/tools/beauty/presets/*.json
    channel/reference.md            library/channel/reference.md in this repo (reviewed)
    branding/logo.png               Workshop/Ref/logo/Shree Lotus Om Spirituality Logo-1.png
    horoscope/<sign>.<ext>          Workshop/Horoscope/*
    broll/<Emotion>/<source>-<slug> Workshop/b-role-videos/{Claude,GoogleFlow}/<Emotion>/*,
                                    Workshop/b-role-videos/pexels/horizontal/<Emotion>/*
    templates/intro.mp4             Workshop/intro-video/<the one .mp4>
    music/<slug>.<ext>              Workshop/background-music/*

Checks (both commands): the reference names an Instagram handle, a Facebook page and an email, and
no WhatsApp or phone number (owner decision, Dec 2026); Shimmer.json has exactly the approved
settings; all 12 signs have an emblem; no two files
claim one object name with different content. Duplicates (same content, same folder) are uploaded once.
Fonts and the Face Landmarker are not uploaded: they are pinned in the repo and baked into the image.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from shree_jobs import library
from shree_jobs.runtime import GcsStorage
from shree_jobs.runtime.storage import Storage, sha256_file

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "gs://jinni-editor-dev-shree-library"  # DEV only, by design
REFERENCE = ROOT / "library" / "channel" / "reference.md"
LOGO = Path("Ref/logo/Shree Lotus Om Spirituality Logo-1.png")
APPROVED_PLANS = [
    ROOT / "contracts/tests/fixtures/fd8bc9bdad744be4b90b29f5220e784a/effects-plan_v3.json",
    ROOT / "contracts/tests/fixtures/806f84b81b9a403ba2d08a430cd56f2c/effects-plan_v3.json",
]
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
NOT_BROLL = {"Tarot_With_Shree_111_Intro_5sec.mp4"}  # channel intro, not B-roll


class SeedError(RuntimeError):
    pass


@dataclass(frozen=True)
class Item:
    src: str
    object: str
    sha256: str
    bytes: int


@dataclass
class Plan:
    items: list[Item]
    skipped: list[str]
    duplicates: list[str]


def _broll_sources(ws: Path) -> list[tuple[str, Path]]:
    base = ws / "b-role-videos"
    out = [(src, base / src) for src in ("Claude", "GoogleFlow") if (base / src).is_dir()]
    if (base / "pexels" / "horizontal").is_dir():
        out.append(("pexels", base / "pexels" / "horizontal"))
    return out


def candidates(ws: Path) -> tuple[list[tuple[Path, str]], list[str]]:
    """(local file, object name) pairs, and what was left out and why."""
    pairs: list[tuple[Path, str]] = []
    skipped: list[str] = []
    for f in sorted((ws / "tools/beauty/presets").glob("*.json")):
        pairs.append((f, f"{library.PRESETS}{f.name}"))
    pairs.append((REFERENCE, library.CHANNEL_REFERENCE))
    if not (ws / LOGO).is_file():
        raise SeedError(f"logo not found: {ws / LOGO}")
    pairs.append((ws / LOGO, library.LOGO))
    for f in sorted((ws / "Horoscope").iterdir()):
        if f.is_file():
            pairs.append((f, library.emblem_object(f.name)))
    for source, folder in _broll_sources(ws):
        for emotion_dir in sorted(p for p in folder.iterdir() if p.is_dir()):
            if emotion_dir.name.lower() not in library.EMOTIONS:
                skipped.append(f"{emotion_dir.relative_to(ws)}: not an emotion folder")
                continue
            for f in sorted(emotion_dir.iterdir()):
                if f.suffix.lower() not in VIDEO_EXTS or f.name in NOT_BROLL:
                    skipped.append(f"{f.relative_to(ws)}: not a B-roll clip")
                    continue
                pairs.append((f, library.broll_object(source, emotion_dir.name, f.name)))
    for other in ("Square", "Vertical"):
        if (ws / "b-role-videos/pexels" / other).is_dir():
            skipped.append(f"b-role-videos/pexels/{other}: not 16:9")
    intros = sorted((ws / "intro-video").glob("*.mp4"))
    if len(intros) == 1:
        pairs.append((intros[0], "templates/intro.mp4"))
    elif intros:
        skipped.append(f"intro-video: {len(intros)} files, which one is approved? (none uploaded)")
    for f in sorted((ws / "background-music").glob("*")):
        if f.is_file():
            stem, _, ext = f.name.rpartition(".")
            pairs.append((f, f"music/{library.slug(stem)}.{ext.lower()}"))
    return pairs, skipped


def check_reference(text: str) -> None:
    library.instagram_handle(text)  # raises if missing
    lines = text.lower().splitlines()
    phone, email = re.compile(r"\+\d[\d ]{8,}"), re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
    found = {
        "Facebook": any("facebook" in line for line in lines),
        "email": any(email.search(line) for line in lines),
    }
    missing = [name for name, ok in found.items() if not ok]
    if missing:
        raise SeedError(f"{library.CHANNEL_REFERENCE} is missing: {', '.join(missing)}")
    if any(phone.search(line) for line in lines):
        raise SeedError(f"{library.CHANNEL_REFERENCE} lists a phone number; only the email is shown")


def check_shimmer(path: Path) -> None:
    ours = {
        k: v
        for k, v in json.loads(path.read_text(encoding="utf-8")).items()
        if k not in ("name", "description")
    }
    for plan in APPROVED_PLANS:
        approved = json.loads(plan.read_text(encoding="utf-8"))["beauty"]["parameters"]
        if ours != approved:
            diff = sorted(k for k in set(ours) | set(approved) if ours.get(k) != approved.get(k))
            raise SeedError(f"Shimmer.json differs from the approved settings in {plan.parent.name}: {diff}")


def make_plan(ws: Path) -> Plan:
    pairs, skipped = candidates(ws)
    check_reference(REFERENCE.read_text(encoding="utf-8"))
    shimmer = ws / "tools/beauty/presets/Shimmer.json"
    if not shimmer.is_file():
        raise SeedError("tools/beauty/presets/Shimmer.json not found")
    check_shimmer(shimmer)
    signs = {o.split("/")[1].split(".")[0] for _, o in pairs if o.startswith(library.EMBLEMS)}
    if missing := sorted(set(library.SIGNS) - signs):
        raise SeedError(f"no emblem for: {', '.join(missing)}")

    items: dict[str, Item] = {}
    seen: dict[tuple[str, str], str] = {}  # (folder, sha) -> object
    duplicates: list[str] = []
    for f, obj in pairs:
        src = str(f.relative_to(ws)) if f.is_relative_to(ws) else str(f.relative_to(ROOT))
        sha = sha256_file(f)
        if obj in items:
            if items[obj].sha256 != sha:
                raise SeedError(f"{obj}: {items[obj].src} and {src} differ but get the same name")
            duplicates.append(f"{src} = {items[obj].src}")
            continue
        folder = obj.rsplit("/", 1)[0]
        if (folder, sha) in seen:
            duplicates.append(f"{src} = {seen[(folder, sha)]}")
            continue
        seen[(folder, sha)] = obj
        items[obj] = Item(src, obj, sha, f.stat().st_size)
    return Plan(sorted(items.values(), key=lambda i: i.object), skipped, duplicates)


def upload(storage: Storage, ws: Path, plan: Plan, bucket: str = BUCKET) -> dict[str, list[str]]:
    done: dict[str, list[str]] = {"uploaded": [], "kept": [], "conflicts": []}
    for it in plan.items:
        uri = f"{bucket}/{it.object}"
        info = storage.stat(uri)
        if info is not None:
            done["kept" if info.sha256 == it.sha256 else "conflicts"].append(it.object)
            continue
        local = ws / it.src if (ws / it.src).is_file() else ROOT / it.src
        storage.upload_file(local, uri)
        done["uploaded"].append(it.object)
        print(f"uploaded {it.object}", flush=True)
    return done


def summary(plan: Plan) -> str:
    by: dict[str, tuple[int, int]] = {}
    for it in plan.items:
        top = it.object.split("/")[0] + (
            "/" + it.object.split("/")[1] if it.object.startswith("broll/") else ""
        )
        n, b = by.get(top, (0, 0))
        by[top] = (n + 1, b + it.bytes)
    rows = [f"  {k:24} {n:4} files {b / 1e6:9.1f} MB" for k, (n, b) in sorted(by.items())]
    total = sum(i.bytes for i in plan.items) / 1e9
    tail = (f"  total: {len(plan.items)} files, {total:.2f} GB; "
            f"{len(plan.duplicates)} duplicates left out, {len(plan.skipped)} skipped")  # fmt: skip
    return "\n".join([*rows, tail])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["plan", "upload"])
    ap.add_argument("--workshop", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        plan = make_plan(a.workshop)
    except (SeedError, library.LibraryError) as e:
        print(f"refused: {e}")
        return 1
    print(f"{BUCKET}\n{summary(plan)}")
    for s in plan.skipped:
        print(f"  skipped: {s}")
    out = Path("library-plan.json")
    report = {"bucket": BUCKET, "items": [asdict(i) for i in plan.items],
              "skipped": plan.skipped, "duplicates": plan.duplicates}  # fmt: skip
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"wrote {out.resolve()}")
    if a.command == "plan":
        return 0
    done = upload(GcsStorage(), a.workshop, plan)
    n = {k: len(v) for k, v in done.items()}
    print(f"uploaded {n['uploaded']}, already there {n['kept']}, conflicts {n['conflicts']}")
    for c in done["conflicts"]:
        print(f"  CONFLICT (not replaced): {c}")
    return 1 if done["conflicts"] else 0


if __name__ == "__main__":
    sys.exit(main())
