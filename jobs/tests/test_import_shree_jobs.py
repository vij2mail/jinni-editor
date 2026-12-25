import shree_jobs


def test_imports() -> None:
    assert shree_jobs.__version__ == "0.1.0"


def test_cli_usage_and_unknown_job(capsys) -> None:  # type: ignore[no-untyped-def]
    from shree_jobs.__main__ import main

    assert main([]) == 2
    assert main(["nope"]) == 1
    assert "not implemented" in capsys.readouterr().out


def test_cli_dispatches_qc(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import shree_jobs.runtime
    from shree_jobs import qc
    from shree_jobs.__main__ import main

    seen = {}
    monkeypatch.setattr(shree_jobs.runtime, "run", lambda argv, work: seen.setdefault("work", work) and 0)
    assert main(["qc", "--args-json", "{}"]) == 0 and seen["work"] is qc.work


def test_cli_dispatches_smoke(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import shree_jobs.smoke
    from shree_jobs.__main__ import main

    monkeypatch.setattr(shree_jobs.smoke, "main", lambda: 0)
    assert main(["smoke"]) == 0


def test_smoke_insists_the_model_mount_is_read_only(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pathlib

    import pytest
    from shree_jobs.smoke import _assert_read_only

    with pytest.raises(AssertionError, match="writable"):
        _assert_read_only(tmp_path)  # an ordinary folder is writable
    assert not (tmp_path / ".smoke-write-test").exists()

    def refuse(self, data):  # type: ignore[no-untyped-def]
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(pathlib.Path, "write_bytes", refuse)
    _assert_read_only(tmp_path)  # EROFS: fine
