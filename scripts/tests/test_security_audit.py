"""security_audit.py: exceptions are dev-only, expire within 30 days and never reach prd."""

import copy
import datetime as dt
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "security_audit", Path(__file__).parents[1] / "security_audit.py"
)
assert _spec and _spec.loader
sa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sa)

REQ = "pillow==13.0.0 \\\n    # via shree-media\nnumpy==2.3.0\n"
TODAY = dt.date(2026, 12, 22)


def _cve() -> dict:
    return next(e for e in sa.load() if e["id"] == "CVE-2026-137940")


def test_the_committed_exceptions_are_valid_today_and_dev_only() -> None:
    sa.validate(sa.load(), TODAY)
    e = _cve()
    assert e["scope"] == "dev" and e["package"] == "pillow" and e["versions"] == ["13.0.0"]
    assert dt.date.fromisoformat(e["expires_on"]) - dt.date.fromisoformat(e["approved_on"]) <= dt.timedelta(
        days=30
    )
    assert [x for x in sa.load() if x["id"] != "CVE-2026-137940"] == []  # nothing else is excepted


def test_dev_ignores_only_that_cve_and_prd_ignores_nothing() -> None:
    assert sa.ignores([_cve()], "dev", REQ, TODAY) == ["CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"]
    assert sa.ignores([_cve()], "prd", REQ, TODAY) == []


def test_not_applied_once_pillow_moves_to_another_version() -> None:
    assert sa.ignores([_cve()], "dev", REQ.replace("13.0.0", "13.2.0"), TODAY) == []


def test_expired_exception_fails_the_audit() -> None:
    e = _cve()
    with pytest.raises(sa.PolicyError, match="expired"):
        sa.ignores([e], "dev", REQ, dt.date.fromisoformat(e["expires_on"]) + dt.timedelta(days=1))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"scope": "prd"}, "dev only"),
        ({"scope": "all"}, "dev only"),
        ({"expires_on": "2027-01-22"}, "within 30 days"),
        ({"mitigation": ""}, "missing mitigation"),
        ({"approved_by": ""}, "missing approved_by"),
        ({"versions": "13.0.0"}, "exact versions"),
    ],
)
def test_bad_exceptions_are_rejected(change: dict, message: str) -> None:
    e = {**copy.deepcopy(_cve()), **change}
    with pytest.raises(sa.PolicyError, match=message):
        sa.validate([e], TODAY)


def test_locked_versions_reads_uv_export() -> None:
    assert sa.locked_versions(REQ) == {"pillow": "13.0.0", "numpy": "2.3.0"}
