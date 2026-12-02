"""Launch AETHER with ``python -m aether``."""

from __future__ import annotations

import sys


def main() -> int:
    try:
        from aether.ui.app import run
    except (ImportError, ModuleNotFoundError) as exc:
        name = getattr(exc, "name", "") or ""
        if name.startswith("PySide6"):
            sys.stderr.write(
                "AETHER's graphical interface requires PySide6.\n"
                "Install it in your project environment with: python -m pip install PySide6\n"
                f"Original error: {exc}\n"
            )
        else:
            sys.stderr.write(f"AETHER could not load a required module: {exc}\n")
        return 1
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
