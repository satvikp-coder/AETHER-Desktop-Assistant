from __future__ import annotations

import io

import main
from aether import __version__


def test_version_exits_without_starting_qt(monkeypatch, capsys) -> None:
    monkeypatch.setattr(main.sys, "argv", ["AETHER.exe", "--version"])

    assert main._run() == 0
    assert capsys.readouterr().out.startswith(f"AETHER {__version__}")


def test_self_test_exit_code_reflects_structured_result(monkeypatch, capsys) -> None:
    monkeypatch.setattr(main.sys, "argv", ["AETHER.exe", "--self-test"])
    monkeypatch.setattr(
        "aether.core.self_test.run_self_test",
        lambda require_voice: {"status": "ok", "checks": [], "version": "1.1.1"},
    )

    assert main._run() == 0
    assert '"status": "ok"' in capsys.readouterr().out


def test_write_output_falls_back_when_flush_is_invalid(monkeypatch) -> None:
    class BrokenStream:
        def write(self, text: str) -> None:
            return None

        def flush(self) -> None:
            raise OSError(22, "Invalid argument")

    fallback = io.StringIO()
    monkeypatch.setattr(main.sys, "stdout", BrokenStream())
    monkeypatch.setattr(main.sys, "__stdout__", BrokenStream())
    monkeypatch.setattr(main.sys, "stderr", fallback)
    monkeypatch.setattr(main.sys, "__stderr__", fallback)

    main._write_output("self-test-result")

    assert "self-test-result" in fallback.getvalue()


def test_write_output_does_not_raise_when_every_stream_is_invalid(monkeypatch) -> None:
    class BrokenStream:
        def write(self, text: str) -> None:
            raise OSError(22, "Invalid argument")

        def flush(self) -> None:
            raise OSError(22, "Invalid argument")

    monkeypatch.setattr(main.sys, "stdout", BrokenStream())
    monkeypatch.setattr(main.sys, "__stdout__", BrokenStream())
    monkeypatch.setattr(main.sys, "stderr", BrokenStream())
    monkeypatch.setattr(main.sys, "__stderr__", BrokenStream())
    def invalid_write(descriptor: int, payload: bytes) -> None:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(main.os, "write", invalid_write)

    main._write_output("self-test-result")


def test_self_test_failure_returns_nonzero(monkeypatch) -> None:
    monkeypatch.setattr(main.sys, "argv", ["AETHER.exe", "--self-test"])
    monkeypatch.setattr(
        "aether.core.self_test.run_self_test",
        lambda require_voice: {"status": "failed", "checks": [], "version": "1.1.1"},
    )

    assert main._run() == 1
