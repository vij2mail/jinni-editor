"""Accepted differences: an explicit, reviewed record of verified differences from an approved edit.

``evals/accepted_differences/<videoId>.json`` lists each accepted difference with the exact check, item
and BOTH exact values (ours and approved), its cause, what was verified, the evidence, the owner's
decision and the date. It is changed only in a reviewed pull request.

How it is applied by ``compare`` results:

* A non-passing check whose every differing item matches an entry exactly becomes ACCEPTED, a status of
  its own (never PASS); the report lists the entries used. If our output changes at all, the values no
  longer match and the check fails again. Tolerances are never widened.
* Only some checks may be accepted, and only from some statuses (``ACCEPTABLE``): keep-range edges (a
  verified analysis-audio difference) and card widths that are already within the graphics standard
  (WARN). Anything else, such as B-roll past its sentence or effects on effect-free sections, can never be
  accepted.
* An entry that matches nothing is reported as a stale acceptance (WARN), so the file cannot hide rot.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from shree_jobs.compare import Check

#: check name -> statuses an acceptance may turn into ACCEPTED
ACCEPTABLE: dict[str, tuple[str, ...]] = {
    "keep ranges": ("FAIL", "WARN"),
    "info card width": ("WARN",),
}
TIME_EPS = 1e-4  # plans store times rounded to 4 decimals

Value = float | int | list[float]


class AcceptedDifference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,79}$")
    check: str
    item: str
    ours: Value
    approved: Value
    cause: str = Field(min_length=20)
    verification: str = Field(min_length=20, description="what was checked before accepting")
    evidence: list[str] = Field(min_length=1)
    decision: str = Field(min_length=10)
    accepted_by: str
    accepted_on: date


class AcceptedDifferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal[1] = 1  # noqa: N815
    videoId: str = Field(pattern=r"^[0-9a-f]{32}$")  # noqa: N815
    reference: str
    accepted: list[AcceptedDifference]

    @model_validator(mode="after")
    def _rules(self) -> AcceptedDifferences:
        ids = [a.id for a in self.accepted]
        if len(ids) != len(set(ids)):
            raise ValueError("acceptance ids must be unique")
        for a in self.accepted:
            if a.check not in ACCEPTABLE:
                raise ValueError(f"{a.id}: check {a.check!r} can never be accepted")
        return self


def load(path: Path) -> AcceptedDifferences | None:
    return (
        AcceptedDifferences.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None
    )


def _same(a: Value, b: Value) -> bool:
    if isinstance(a, list) or isinstance(b, list):
        return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b)
                and all(abs(x - y) <= TIME_EPS for x, y in zip(a, b, strict=True)))  # fmt: skip
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    return abs(float(a) - float(b)) <= TIME_EPS


def apply(
    checks: list[Check], acc: AcceptedDifferences | None
) -> tuple[list[Check], list[AcceptedDifference]]:
    """(checks with ACCEPTED where every differing item is covered, the entries that were used)."""
    if acc is None:
        return checks, []
    used: list[AcceptedDifference] = []
    matched_any: set[str] = set()  # entries that match an item, whether or not the check is fully covered
    out: list[Check] = []
    for c in checks:
        if c.status not in ACCEPTABLE.get(c.name, ()) or not c.items:
            out.append(c)
            continue
        matched: dict[str, AcceptedDifference] = {}
        for it in c.items:
            for a in acc.accepted:
                if a.check == c.name and a.item == it["key"] and _same(a.ours, it["ours"]) \
                        and _same(a.approved, it["approved"]):  # fmt: skip
                    matched[it["key"]] = a
                    matched_any.add(a.id)
        ids = ", ".join(a.id for a in matched.values())
        if len(matched) == len(c.items):
            used += matched.values()
            out.append(Check(c.name, "ACCEPTED", f"{c.detail} | accepted: {ids}", c.items))
        else:
            missing = ", ".join(it["key"] for it in c.items if it["key"] not in matched)
            also = f" (matching entries, not applied while others fail: {ids})" if ids else ""
            out.append(Check(c.name, c.status, f"{c.detail} | not accepted: {missing}{also}", c.items))
    stale = [a.id for a in acc.accepted if a.id not in matched_any]
    out.append(Check("accepted differences", "WARN" if stale else "PASS",
                     f"stale (match nothing): {', '.join(stale)}" if stale
                     else f"{len(used)} applied from {acc.reference}"))  # fmt: skip
    return out, used
