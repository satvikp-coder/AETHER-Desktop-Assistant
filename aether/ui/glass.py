"""Optional native Windows 11 backdrop effects with a safe Qt fallback."""

from __future__ import annotations

import ctypes
import logging
import sys

_LOGGER = logging.getLogger(__name__)
_DWMWA_SYSTEMBACKDROP_TYPE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMSBT_TRANSIENTWINDOW = 2
_DWMWCP_ROUND = 2


def enable_windows_glass(window: object) -> bool:
    """Enable a transient acrylic backdrop and rounded corners when supported."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(window.winId())  # type: ignore[attr-defined]
        backdrop = ctypes.c_int(_DWMSBT_TRANSIENTWINDOW)
        corners = ctypes.c_int(_DWMWCP_ROUND)
        dwmapi = ctypes.windll.dwmapi
        first = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(_DWMWA_SYSTEMBACKDROP_TYPE),
            ctypes.byref(backdrop),
            ctypes.sizeof(backdrop),
        )
        second = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(_DWMWA_WINDOW_CORNER_PREFERENCE),
            ctypes.byref(corners),
            ctypes.sizeof(corners),
        )
        if first != 0 or second != 0:
            _LOGGER.debug("Native glass attributes were not accepted: %s, %s", first, second)
            return False
        return True
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        _LOGGER.debug("Using the Qt glass fallback because native backdrop setup failed: %s", exc)
        return False


__all__ = ["enable_windows_glass"]
