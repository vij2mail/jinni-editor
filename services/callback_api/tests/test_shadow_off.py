"""Owner decision Dec 31, 2026: the DEV cloud service keeps every shadow LLM node OFF until that node's own
evaluation passes (scripts/dev/shadow_eval.py, reviewed with the owner). Turning one on is a deliberate,
reviewed change to this test, the wiring and Terraform together."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
APP = ROOT / "services/callback_api/callback_api/app.py"


def test_callback_api_commits_reviewed_decisions_only() -> None:
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "NoDecisions" in called
    assert "ShadowDecisions" not in called and "ShadowDecisions" not in APP.read_text(encoding="utf-8")


def test_terraform_sets_no_shadow_nodes_or_llm_settings() -> None:
    for tf in (ROOT / "infra").rglob("*.tf"):
        text = tf.read_text(encoding="utf-8")
        for name in ("SHREE_SHADOW_NODES", "SHREE_LLM_MODEL", "SHREE_LLM_PRICE"):
            assert name not in text, f"{tf.relative_to(ROOT)} sets {name}: shadow nodes stay off in the cloud"
