"""Launch AETHER or run its offline executable verification."""

from __future__ import annotations

import json
import os
import sys


def _write_output(text: str) -> None:
    payload = (text + "\n").encode("utf-8")
    candidates = (sys.stdout, sys.__stdout__, sys.stderr, sys.__stderr__)
    attempted: set[int] = set()
    for stream in candidates:
        if stream is None or id(stream) in attempted:
            continue
        attempted.add(id(stream))
        try:
            stream.write(payload.decode("utf-8"))
            stream.flush()
            return
        except (OSError, ValueError):
            # Windowed launchers and redirected shells can leave closed streams.
            continue
    for descriptor in (1, 2):
        try:
            os.write(descriptor, payload)
            return
        except OSError:
            continue


def _run() -> int:
    arguments = sys.argv[1:]
    if "--version" in arguments:
        from aether import __version__

        _write_output(f"AETHER {__version__}")
        return 0
    if "--self-test" in arguments:
        from aether.core.self_test import run_self_test

        result = run_self_test(require_voice=os.environ.get("AETHER_INCLUDE_VOICE") == "1")
        _write_output(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["status"] == "ok" else 1
    from aether.__main__ import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_run())
