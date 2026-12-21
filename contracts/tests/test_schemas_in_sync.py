from shree_contracts.export import main


def test_exported_schemas_are_current() -> None:
    assert main(["--check"]) == 0, "run: uv run python -m shree_contracts.export"
