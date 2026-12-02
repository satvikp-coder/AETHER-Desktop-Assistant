"""Windows desktop, hardware, and GUI automation tools with lazy dependencies."""

from __future__ import annotations

import asyncio
import ctypes
import difflib
import logging
import os
import shutil
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from aether.core.config import app_data_dir
from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.registry import ToolRegistry, object_schema

_T = TypeVar("_T")
_LOGGER = logging.getLogger(__name__)
_WINDOW_MATCH_THRESHOLD = 78.0
_WINDOW_AMBIGUITY_GAP = 5.0


def _windows_only(operation: str) -> ToolResult | None:
    if sys.platform == "win32":
        return None
    return ToolResult.failure(f"{operation} is supported only on Windows.", error="unsupported_platform")


def _press_virtual_key(virtual_key: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    keybd_event = user32.keybd_event
    keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ulong, ctypes.c_size_t]
    keybd_event.restype = None
    keybd_event(virtual_key, 0, 0, 0)
    keybd_event(virtual_key, 0, 0x0002, 0)  # KEYEVENTF_KEYUP


def volume(action: str, value: float | None = None, *, context: ToolContext) -> ToolResult:
    """Set absolute output volume with pycaw, or emit standard media volume keys."""
    del context
    unsupported = _windows_only("Volume control")
    if unsupported:
        return unsupported
    if action == "set":
        if value is None or not 0 <= value <= 100:
            return ToolResult.failure("volume action 'set' requires value between 0 and 100.")
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            device = AudioUtilities.GetSpeakers()
            interface = device.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
            endpoint = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
            endpoint.SetMasterVolumeLevelScalar(float(value) / 100.0, None)
            actual = float(endpoint.GetMasterVolumeLevelScalar()) * 100.0
            return ToolResult(
                success=True,
                message=f"System volume set to {actual:.0f}%.",
                data={"action": action, "volume_percent": round(actual, 2)},
            )
        except ImportError as exc:
            return ToolResult.failure(
                "Absolute volume control requires the optional pycaw and comtypes packages.",
                error=str(exc),
            )
        except Exception as exc:  # pycaw/comtypes expose backend-specific COM failures
            return ToolResult.failure("Could not set the Windows audio endpoint volume.", error=str(exc))

    if action in {"up", "down"}:
        steps = 1 if value is None else value
        if isinstance(steps, bool) or not isinstance(steps, (int, float)) or not float(steps).is_integer():
            return ToolResult.failure("Volume up/down value must be a whole number of key presses from 1 to 20.")
        count = int(steps)
        if not 1 <= count <= 20:
            return ToolResult.failure("Volume up/down value must be from 1 to 20 key presses.")
        key = 0xAF if action == "up" else 0xAE  # VK_VOLUME_UP / VK_VOLUME_DOWN
        try:
            for _ in range(count):
                _press_virtual_key(key)
        except OSError as exc:
            return ToolResult.failure("Could not send the Windows volume key.", error=str(exc))
        return ToolResult(
            success=True,
            message=f"Sent {count} volume {action} key press(es).",
            data={"action": action, "steps": count},
        )
    if action == "mute":
        if value is not None:
            return ToolResult.failure("volume action 'mute' does not accept a value; it toggles mute.")
        try:
            _press_virtual_key(0xAD)  # VK_VOLUME_MUTE
        except OSError as exc:
            return ToolResult.failure("Could not send the Windows mute key.", error=str(exc))
        return ToolResult(success=True, message="Toggled system mute.", data={"action": action})
    return ToolResult.failure(f"Unsupported volume action: {action!r}.")


def brightness(action: str, value: int | None = None, *, context: ToolContext) -> ToolResult:
    """Set or relatively adjust displays through screen_brightness_control."""
    del context
    unsupported = _windows_only("Brightness control")
    if unsupported:
        return unsupported
    try:
        import screen_brightness_control as sbc
    except ImportError as exc:
        return ToolResult.failure(
            "Brightness control requires the optional screen_brightness_control package.",
            error=str(exc),
        )

    try:
        current_values = [int(item) for item in sbc.get_brightness()]
        if not current_values:
            return ToolResult.failure("No controllable display brightness was reported by Windows.")
        current = current_values[0]
        if action == "set":
            if value is None or not 0 <= value <= 100:
                return ToolResult.failure("brightness action 'set' requires value between 0 and 100.")
            target = int(value)
        elif action in {"up", "down"}:
            step = 10 if value is None else value
            if not 1 <= step <= 100:
                return ToolResult.failure("Brightness adjustment value must be between 1 and 100.")
            target = max(0, min(100, current + (step if action == "up" else -step)))
        else:
            return ToolResult.failure(f"Unsupported brightness action: {action!r}.")
        sbc.set_brightness(target)
        reported = [int(item) for item in sbc.get_brightness()]
        return ToolResult(
            success=True,
            message=f"Display brightness set to {target}%.",
            data={
                "action": action,
                "previous_percent": current_values,
                "requested_percent": target,
                "reported_percent": reported,
            },
        )
    except Exception as exc:  # display backends expose WMI and monitor-specific failures
        return ToolResult.failure(
            "Windows could not change display brightness; this may be unsupported on an external monitor.",
            error=str(exc),
        )


def _powershell_executable() -> str:
    executable = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not executable and sys.platform == "win32":
        executable = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    if not executable:
        raise FileNotFoundError("PowerShell was not found.")
    return executable


def wifi_toggle(enabled: bool, *, context: ToolContext) -> ToolResult:
    """Enable or disable physical wireless adapters, never unrelated network devices."""
    del context
    unsupported = _windows_only("Wi-Fi adapter control")
    if unsupported:
        return unsupported
    operation = "Enable-NetAdapter" if enabled else "Disable-NetAdapter"
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$adapters = @(Get-NetAdapter -Physical -ErrorAction Stop | Where-Object { "
        "$_.InterfaceDescription -match '(?i)(wireless|wi-?fi|802\\.11)' -or "
        "$_.Name -match '(?i)^wi-?fi' }); "
        "if ($adapters.Count -eq 0) { throw 'No physical Wi-Fi adapter was found.' }; "
        f"$adapters | {operation} -Confirm:$false -ErrorAction Stop; "
        "($adapters | Select-Object -ExpandProperty Name) -join ', '"
    )
    try:
        completed = subprocess.run(
            [_powershell_executable(), "-NoProfile", "-NonInteractive", "-Command", script],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ToolResult.failure("Could not run the Windows Wi-Fi adapter command.", error=str(exc))
    output = (completed.stdout or "").strip()
    error_output = (completed.stderr or "").strip()
    if completed.returncode != 0:
        diagnostic = error_output or output or f"PowerShell exited with code {completed.returncode}."
        lowered = diagnostic.lower()
        if any(term in lowered for term in ("access is denied", "access denied", "administrator", "elevat", "0x80070005")):
            message = "Changing Wi-Fi adapters requires an elevated administrator session. " + diagnostic[:500]
        else:
            message = "Windows could not change the Wi-Fi adapter state: " + diagnostic[:500]
        return ToolResult.failure(message, error=diagnostic[:1000], returncode=completed.returncode)
    adapters = [item.strip() for item in output.split(",") if item.strip()]
    return ToolResult(
        success=True,
        message=f"Wi-Fi adapters {'enabled' if enabled else 'disabled'}: {', '.join(adapters) or 'completed'}.",
        data={"enabled": enabled, "adapters": adapters},
    )


def _run_async(factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Run WinRT awaitables even when the caller already owns an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())

    result: list[_T] = []
    errors: list[BaseException] = []

    def runner() -> None:
        try:
            result.append(asyncio.run(factory()))
        except BaseException as exc:  # propagate the original WinRT exception on the caller thread
            errors.append(exc)

    thread = threading.Thread(target=runner, name="aether-winrt", daemon=True)
    thread.start()
    thread.join(timeout=45)
    if thread.is_alive():
        raise TimeoutError("Windows Runtime radio operation timed out.")
    if errors:
        raise errors[0]
    if not result:
        raise RuntimeError("Windows Runtime radio operation returned no result.")
    return result[0]


def bluetooth_toggle(enabled: bool, *, context: ToolContext) -> ToolResult:
    """Use WinRT Radio APIs to affect Bluetooth radios only."""
    del context
    unsupported = _windows_only("Bluetooth radio control")
    if unsupported:
        return unsupported

    async def change_radios() -> list[dict[str, str]]:
        from winsdk.windows.devices.radios import (
            Radio,
            RadioAccessStatus,
            RadioKind,
            RadioState,
        )

        radios = await Radio.get_radios_async()
        bluetooth = [radio for radio in radios if radio.kind == RadioKind.bluetooth]
        if not bluetooth:
            raise RuntimeError("No Windows Bluetooth radio was found.")
        target = RadioState.on if enabled else RadioState.off
        changed: list[dict[str, str]] = []
        for radio in bluetooth:
            access = await radio.set_state_async(target)
            if access != RadioAccessStatus.allowed:
                raise PermissionError(f"Windows denied Bluetooth radio access: {access}.")
            changed.append({"name": str(radio.name), "state": str(radio.state)})
        return changed

    try:
        changed = _run_async(change_radios)
        return ToolResult(
            success=True,
            message=f"Bluetooth radio(s) turned {'on' if enabled else 'off'} through Windows Runtime.",
            data={"enabled": enabled, "radios": changed},
        )
    except ImportError as exc:
        return ToolResult.failure(
            "Bluetooth control requires the optional winsdk package; no PnP devices were changed.",
            error=str(exc),
        )
    except PermissionError as exc:
        return ToolResult.failure(
            f"Windows denied Bluetooth radio access: {exc} Check app privacy permissions and try again.",
            error=str(exc),
        )
    except Exception as exc:  # WinRT projects native radio errors into several Python exception types
        return ToolResult.failure("Could not change the Windows Bluetooth radio state.", error=str(exc))


class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_ulong),
        ("monitor", _Rect),
        ("work", _Rect),
        ("flags", ctypes.c_ulong),
    ]


def snap_window(position: str, *, context: ToolContext) -> ToolResult:
    """Snap the foreground window into the current monitor work area using user32."""
    del context
    unsupported = _windows_only("Window snapping")
    if unsupported:
        return unsupported
    if position not in {"left", "right", "maximize"}:
        return ToolResult.failure("Window position must be left, right, or maximize.")
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        window = user32.GetForegroundWindow()
        if not window:
            return ToolResult.failure("No foreground window is available to snap.")

        if position == "maximize":
            user32.ShowWindow(ctypes.c_void_p(window), 3)  # SW_MAXIMIZE
        else:
            user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            monitor = user32.MonitorFromWindow(ctypes.c_void_p(window), 2)  # MONITOR_DEFAULTTONEAREST
            info = _MonitorInfo()
            info.size = ctypes.sizeof(info)
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MonitorInfo)]
            user32.GetMonitorInfoW.restype = ctypes.c_int
            if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            user32.ShowWindow(ctypes.c_void_p(window), 9)  # SW_RESTORE
            width = max(1, (info.work.right - info.work.left) // 2)
            left = info.work.left if position == "left" else info.work.right - width
            height = max(1, info.work.bottom - info.work.top)
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
            if not user32.SetWindowPos(
                ctypes.c_void_p(window),
                None,
                left,
                info.work.top,
                width,
                height,
                0x0010 | 0x0004,  # SWP_NOACTIVATE | SWP_NOZORDER
            ):
                raise ctypes.WinError(ctypes.get_last_error())

        length = user32.GetWindowTextLengthW(ctypes.c_void_p(window))
        buffer = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(ctypes.c_void_p(window), buffer, len(buffer))
        return ToolResult(
            success=True,
            message=f"Snapped foreground window to {position}.",
            data={"position": position, "window_title": buffer.value, "hwnd": int(window)},
        )
    except (AttributeError, OSError) as exc:
        return ToolResult.failure("Could not snap the foreground Windows window.", error=str(exc))


def _window_handle(window: Any) -> int | None:
    raw = getattr(window, "_hWnd", getattr(window, "_hwnd", None))
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _same_window(first: Any, second: Any) -> bool:
    if first is second:
        return True
    first_handle, second_handle = _window_handle(first), _window_handle(second)
    return first_handle is not None and first_handle == second_handle


def _window_title_score(query: str, candidate: str) -> float:
    folded_query, folded_candidate = _normalize_visible_text(query), _normalize_visible_text(candidate)
    if not folded_query or not folded_candidate:
        return 0.0
    if folded_query == folded_candidate:
        return 100.0
    try:
        from rapidfuzz import fuzz

        return max(
            float(fuzz.WRatio(folded_query, folded_candidate)),
            float(fuzz.partial_ratio(folded_query, folded_candidate)) * 0.98,
        )
    except (ImportError, ModuleNotFoundError):
        score = difflib.SequenceMatcher(None, folded_query, folded_candidate).ratio() * 100.0
        if folded_query in folded_candidate or folded_candidate in folded_query:
            return min(98.0, score + 25.0)
        return score


def _select_titled_window(pygetwindow: Any, requested_title: str) -> tuple[Any, float, str]:
    windows: list[Any] = []
    for window in pygetwindow.getAllWindows():
        try:
            if str(window.title).strip() and bool(getattr(window, "visible", True)):
                windows.append(window)
        except Exception:
            _LOGGER.debug("Skipping a window whose title/visibility could not be read.", exc_info=True)
    if not windows:
        raise ValueError("No visible titled windows are available; no window was changed.")

    normalized = _normalize_visible_text(requested_title)
    exact = [window for window in windows if _normalize_visible_text(str(window.title)) == normalized]
    if len(exact) == 1:
        return exact[0], 100.0, "exact"
    if len(exact) > 1:
        choices = ", ".join(repr(str(window.title)) for window in exact[:5])
        raise ValueError(f"Ambiguous exact window title {requested_title!r}: {choices}. No window was changed.")

    ranked = sorted(
        ((_window_title_score(requested_title, str(window.title)), window) for window in windows),
        key=lambda pair: (-pair[0], _normalize_visible_text(str(pair[1].title))),
    )
    best_score = ranked[0][0]
    if best_score < _WINDOW_MATCH_THRESHOLD:
        suggestions = ", ".join(repr(str(window.title)) for _, window in ranked[:3])
        raise ValueError(
            f"No confident window-title match for {requested_title!r} (best score {best_score:.1f}). "
            f"Closest titles: {suggestions}. No window was changed."
        )
    close = [pair for pair in ranked if best_score - pair[0] < _WINDOW_AMBIGUITY_GAP]
    if len(close) > 1:
        choices = ", ".join(f"{str(window.title)!r} [{score:.1f}]" for score, window in close[:5])
        raise ValueError(f"Ambiguous fuzzy window title {requested_title!r}: {choices}. No window was changed.")
    return ranked[0][1], ranked[0][0], "fuzzy"


def window_control(action: str, title: str | None = None, *, context: ToolContext) -> ToolResult:
    """Control a verified foreground window or a uniquely matched titled window."""

    unsupported = _windows_only("Window control")
    if unsupported:
        return unsupported
    if action not in {"focus", "minimize", "maximize", "restore"}:
        return ToolResult.failure("Window action must be focus, minimize, maximize, or restore.")
    if title is not None and (not title.strip() or "\x00" in title):
        return ToolResult.failure("A supplied window title must be non-empty and contain no NUL characters; no foreground fallback was used.")
    try:
        import pygetwindow
    except ImportError as exc:
        return ToolResult.failure("Window control requires the optional pygetwindow package.", error=str(exc))

    action_attempted = False
    try:
        if title is None:
            target = pygetwindow.getActiveWindow()
            if target is None:
                return ToolResult.failure("No foreground window is available; no window was changed.")
            score, match_type = 100.0, "foreground"
        else:
            target, score, match_type = _select_titled_window(pygetwindow, title.strip())
        original_title = str(target.title)

        # Revalidate immediately before mutation. A title match never falls back
        # to the foreground window, and a foreground request aborts on a race.
        if title is None:
            current = pygetwindow.getActiveWindow()
            if current is None or not _same_window(target, current):
                return ToolResult.failure("The foreground window changed before the action; no window was changed.")
        elif str(target.title) != original_title:
            return ToolResult.failure("The matched window changed before the action; no window was changed.")

        if action == "focus":
            action_attempted = True
            if bool(getattr(target, "isMinimized", False)):
                target.restore()
            target.activate()
            active = pygetwindow.getActiveWindow()
            confirmed = active is not None and _same_window(target, active)
        elif action == "minimize":
            action_attempted = True
            target.minimize()
            confirmed = bool(target.isMinimized)
        elif action == "maximize":
            action_attempted = True
            if bool(getattr(target, "isMinimized", False)):
                target.restore()
            target.maximize()
            confirmed = bool(target.isMaximized)
        else:
            action_attempted = True
            target.restore()
            confirmed = not bool(target.isMinimized) and not bool(target.isMaximized)

        result_data = {
            "action": action,
            "requested_title": title,
            "window_title": original_title,
            "hwnd": _window_handle(target),
            "match_type": match_type,
            "match_score": round(score, 2),
            "action_attempted": action_attempted,
            "confirmed": confirmed,
        }
        if not confirmed:
            return ToolResult.failure(
                f"Window {action} was requested for {original_title!r}, but the expected state was not confirmed.",
                error="window_state_unconfirmed",
                **result_data,
            )
        context.log(f"Confirmed window {action} for {original_title!r}.")
        return ToolResult(success=True, message=f"Confirmed window {action} for {original_title!r}.", data=result_data)
    except Exception as exc:  # pygetwindow wraps platform-specific backend failures
        return ToolResult.failure(
            f"Window control failed or is unconfirmed; no further action was taken: {exc}",
            error=str(exc),
            action=action,
            requested_title=title,
            action_attempted=action_attempted,
        )


def media_control(action: str, *, context: ToolContext) -> ToolResult:
    """Send a standard Windows media virtual key to the active session."""
    del context
    unsupported = _windows_only("Media control")
    if unsupported:
        return unsupported
    keys = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2}
    if action not in keys:
        return ToolResult.failure(f"Unsupported media action: {action!r}.")
    try:
        _press_virtual_key(keys[action])
    except OSError as exc:
        return ToolResult.failure("Could not send the Windows media key.", error=str(exc))
    return ToolResult(success=True, message=f"Sent media command: {action}.", data={"action": action})


def _reserve_new_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)


def _discard_incomplete_screenshot(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOGGER.warning("Could not remove incomplete screenshot: %s", path, exc_info=True)


def _mss_screenshot(target: Path) -> tuple[int, int]:
    """Capture the virtual all-monitor rectangle through mss without Pillow."""

    import mss
    from mss.tools import to_png

    with mss.mss() as capture:
        raw = capture.grab(capture.monitors[0])
        to_png(raw.rgb, raw.size, output=str(target))
        return int(raw.width), int(raw.height)


def take_screenshot(path: str | None = None, *, context: ToolContext) -> ToolResult:
    """Capture all screens with mss (or Pillow fallback) without overwriting files."""
    del context
    try:
        if path:
            target = Path(path).expanduser()
            if target.suffix == "":
                target = target.with_suffix(".png")
            if target.suffix.lower() != ".png":
                return ToolResult.failure("Screenshot path must have a .png extension.")
            target = target.resolve(strict=False)
        else:
            directory = app_data_dir() / "screenshots"
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            target = directory / f"screenshot-{stamp}.png"
        _reserve_new_png(target)
    except FileExistsError:
        return ToolResult.failure(f"Refusing to overwrite an existing file: {target}")
    except OSError as exc:
        return ToolResult.failure(f"Could not create screenshot destination: {target}", error=str(exc))

    mss_error: BaseException | None = None
    try:
        try:
            width, height = _mss_screenshot(target)
        except ImportError as exc:
            mss_error = exc
        except Exception as exc:  # mss exposes platform-specific ScreenShotError and OSError failures
            mss_error = exc
            _LOGGER.debug("mss screenshot failed; trying Pillow ImageGrab.", exc_info=True)
        else:
            return ToolResult(
                success=True,
                message=f"Screenshot saved to {target} using mss.",
                data={"path": str(target), "bytes": target.stat().st_size, "width": width, "height": height, "backend": "mss"},
            )

        try:
            from PIL import ImageGrab

            image = ImageGrab.grab(all_screens=True)
            image.save(target, format="PNG")
            return ToolResult(
                success=True,
                message=f"Screenshot saved to {target} using Pillow" + (" after mss failed." if mss_error else "."),
                data={
                    "path": str(target),
                    "bytes": target.stat().st_size,
                    "width": image.width,
                    "height": image.height,
                    "backend": "Pillow ImageGrab",
                    "mss_error": str(mss_error) if mss_error else None,
                },
            )
        except ImportError as exc:
            _discard_incomplete_screenshot(target)
            detail = f" mss error: {mss_error};" if mss_error else ""
            return ToolResult.failure(
                f"Screenshots require the optional mss or Pillow package; neither backend succeeded.{detail}",
                error=str(exc),
            )
        except Exception as exc:  # Pillow and platform capture backends use varied exception types
            _discard_incomplete_screenshot(target)
            detail = f" mss also failed: {mss_error};" if mss_error else ""
            return ToolResult.failure(f"Could not capture or save the screenshot.{detail}", error=str(exc))
    except OSError as exc:
        _discard_incomplete_screenshot(target)
        return ToolResult.failure("Could not finalize the screenshot file.", error=str(exc))


def clipboard(action: str, text: str | None = None, *, context: ToolContext) -> ToolResult:
    """Read text or replace the clipboard; registered conservatively as state-changing."""
    del context
    try:
        import pyperclip
    except ImportError as exc:
        return ToolResult.failure("Clipboard access requires the optional pyperclip package.", error=str(exc))
    try:
        if action == "read":
            if text is not None:
                return ToolResult.failure("clipboard action 'read' does not accept text.")
            value = pyperclip.paste()
            if not isinstance(value, str):
                value = str(value)
            return ToolResult(
                success=True,
                message=f"Read {len(value)} clipboard character(s).",
                data={"text": value, "characters": len(value)},
            )
        if action == "write":
            if text is None:
                return ToolResult.failure("clipboard action 'write' requires text (an empty string is allowed).")
            pyperclip.copy(text)
            return ToolResult(
                success=True,
                message=f"Wrote {len(text)} character(s) to the clipboard.",
                data={"characters": len(text)},
            )
        return ToolResult.failure("Clipboard action must be read or write.")
    except Exception as exc:  # pyperclip uses platform-specific clipboard backend exceptions
        return ToolResult.failure("Could not access the system clipboard.", error=str(exc))


@dataclass(frozen=True)
class _OcrEntry:
    text: str
    confidence: float
    left: float
    top: float
    right: float
    bottom: float

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) / 2


def _normalize_visible_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(normalized.split())


def _ocr_candidates(entries: list[_OcrEntry]) -> list[tuple[str, list[_OcrEntry], float]]:
    """Include individual OCR boxes and short same-line sequences for split phrases."""
    ordered = sorted(entries, key=lambda item: (round(item.center_y / 12), item.left))
    candidates: list[tuple[str, list[_OcrEntry], float]] = []
    for start, first in enumerate(ordered):
        sequence = [first]
        candidates.append((first.text, sequence.copy(), first.confidence))
        previous = first
        for entry in ordered[start + 1 : start + 12]:
            line_tolerance = max(12.0, first.bottom - first.top)
            if abs(entry.center_y - first.center_y) > line_tolerance or entry.left < previous.left:
                continue
            sequence.append(entry)
            candidates.append(
                (
                    " ".join(item.text for item in sequence),
                    sequence.copy(),
                    sum(item.confidence for item in sequence) / len(sequence),
                )
            )
            previous = entry
        if len(candidates) >= 500:
            break
    return candidates


def gui_click_text(text: str, confidence: float = 0.6, *, context: ToolContext) -> ToolResult:
    """Find exact or Unicode/case/whitespace-normalized visible text using local OCR."""
    del context
    if not text.strip():
        return ToolResult.failure("Text to click must not be empty.")
    if not 0 <= confidence <= 1:
        return ToolResult.failure("OCR confidence must be between 0 and 1.")
    try:
        import numpy as np
        import pyautogui
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        return ToolResult.failure(
            "Text clicking requires the optional pyautogui, numpy, Pillow, and rapidocr_onnxruntime packages.",
            error=str(exc),
        )

    try:
        screenshot = pyautogui.screenshot()
        # RapidOCR expects a BGR ndarray, while pyautogui captures RGB.
        image = np.ascontiguousarray(np.asarray(screenshot)[:, :, ::-1])
        raw_result, _elapsed = RapidOCR()(image)
    except Exception as exc:  # native OCR and screenshot backends expose varied exception classes
        return ToolResult.failure("Could not capture the screen or run local OCR.", error=str(exc)[:1000])

    entries: list[_OcrEntry] = []
    for row in raw_result or []:
        try:
            box, visible_text, score = row
            points = [(float(point[0]), float(point[1])) for point in box]
            if not points:
                continue
            score_value = float(score)
            if score_value < confidence:
                continue
            entries.append(
                _OcrEntry(
                    text=str(visible_text),
                    confidence=score_value,
                    left=min(point[0] for point in points),
                    top=min(point[1] for point in points),
                    right=max(point[0] for point in points),
                    bottom=max(point[1] for point in points),
                )
            )
        except (IndexError, TypeError, ValueError):
            continue

    target = _normalize_visible_text(text)
    exact: list[tuple[str, list[_OcrEntry], float]] = []
    normalized: list[tuple[str, list[_OcrEntry], float]] = []
    for candidate in _ocr_candidates(entries):
        if candidate[0] == text:
            exact.append(candidate)
        if _normalize_visible_text(candidate[0]) == target:
            normalized.append(candidate)
    matches = exact or normalized
    if not matches:
        visible = list(dict.fromkeys(entry.text for entry in entries))[:30]
        return ToolResult.failure(
            f"Visible text {text!r} was not found at confidence >= {confidence:.2f}; no click was performed.",
            error="ocr_no_match",
            requested_text=text,
            visible_text=visible,
            hint="Try the exact visible phrase, improve the window's visibility, or lower confidence slightly.",
        )

    _matched_text, boxes, match_confidence = max(matches, key=lambda item: item[2])
    x = round((min(item.left for item in boxes) + max(item.right for item in boxes)) / 2)
    y = round((min(item.top for item in boxes) + max(item.bottom for item in boxes)) / 2)
    try:
        pyautogui.click(x=x, y=y)
    except Exception as exc:  # pyautogui wraps platform-specific failures
        return ToolResult.failure("Text was found, but the mouse click failed.", error=str(exc))
    return ToolResult(
        success=True,
        message=f"Clicked {_matched_text!r} at ({x}, {y}).",
        data={
            "requested_text": text,
            "matched_text": _matched_text,
            "x": x,
            "y": y,
            "ocr_confidence": round(match_confidence, 4),
            "match_type": "exact" if exact else "normalized",
        },
    )


def gui_type_text(text: str, interval: float = 0.02, *, context: ToolContext) -> ToolResult:
    """Type literal text through pyautogui at a bounded per-key interval."""
    del context
    if not text:
        return ToolResult.failure("Text to type must not be empty.")
    if not 0 <= interval <= 2:
        return ToolResult.failure("Typing interval must be between 0 and 2 seconds.")
    try:
        import pyautogui
    except ImportError as exc:
        return ToolResult.failure("GUI typing requires the optional pyautogui package.", error=str(exc))
    try:
        pyautogui.write(text, interval=interval)
    except Exception as exc:
        return ToolResult.failure("GUI typing failed.", error=str(exc))
    return ToolResult(
        success=True,
        message=f"Typed {len(text)} character(s).",
        data={"characters": len(text), "interval_seconds": interval},
    )


def gui_hotkey(keys: list[str], *, context: ToolContext) -> ToolResult:
    """Press one ordered keyboard shortcut through pyautogui."""
    del context
    normalized = [key.strip().lower() for key in keys]
    if not normalized or any(not key for key in normalized):
        return ToolResult.failure("Hotkey must contain non-empty key names.")
    try:
        import pyautogui
    except ImportError as exc:
        return ToolResult.failure("GUI hotkeys require the optional pyautogui package.", error=str(exc))
    valid_keys = set(pyautogui.KEYBOARD_KEYS)
    invalid = [key for key in normalized if key not in valid_keys]
    if invalid:
        return ToolResult.failure(f"Unsupported pyautogui key name(s): {', '.join(invalid)}", invalid_keys=invalid)
    try:
        pyautogui.hotkey(*normalized)
    except Exception as exc:
        return ToolResult.failure("GUI hotkey failed.", error=str(exc))
    return ToolResult(success=True, message=f"Pressed hotkey: {' + '.join(normalized)}.", data={"keys": normalized})


def register_tools(registry: ToolRegistry) -> None:
    """Register Windows OS and GUI tools without importing native dependencies."""
    registry.register(
        "volume",
        "Control Windows output volume. 'set' uses pycaw with value 0-100; 'up'/'down' use optional value as 1-20 key presses; 'mute' toggles mute.",
        object_schema(
            {
                "action": {"type": "string", "enum": ["set", "up", "down", "mute"]},
                "value": {"type": "number", "minimum": 0, "maximum": 100},
            },
            required=("action",),
        ),
        volume,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "brightness",
        "Set display brightness (value 0-100), or adjust up/down by value percentage points (default 10).",
        object_schema(
            {
                "action": {"type": "string", "enum": ["set", "up", "down"]},
                "value": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            required=("action",),
        ),
        brightness,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "wifi_toggle",
        "Enable or disable actual physical Windows Wi-Fi adapters. Administrator elevation may be required.",
        object_schema({"enabled": {"type": "boolean"}}, required=("enabled",)),
        wifi_toggle,
        RiskLevel.DESTRUCTIVE,
    )
    registry.register(
        "bluetooth_toggle",
        "Enable or disable Bluetooth radios only through Windows Runtime; never disables unrelated PnP devices.",
        object_schema({"enabled": {"type": "boolean"}}, required=("enabled",)),
        bluetooth_toggle,
        RiskLevel.DESTRUCTIVE,
    )
    registry.register(
        "snap_window",
        "Snap the current foreground window left or right on its monitor, or maximize it.",
        object_schema(
            {"position": {"type": "string", "enum": ["left", "right", "maximize"]}},
            required=("position",),
        ),
        snap_window,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "window_control",
        "Focus, minimize, maximize, or restore the current foreground window, or a unique exact/high-confidence fuzzy title match. Revalidates targets and never falls back to foreground after a failed title match.",
        object_schema(
            {
                "action": {"type": "string", "enum": ["focus", "minimize", "maximize", "restore"]},
                "title": {"type": "string", "minLength": 1, "maxLength": 1000, "description": "Optional exact or fuzzy window title; omit to use the revalidated foreground window."},
            },
            required=("action",),
        ),
        window_control,
        RiskLevel.STATE_CHANGE,
        ("window",),
    )
    registry.register(
        "media_control",
        "Send a Windows play/pause, next, previous, or stop media key.",
        object_schema(
            {"action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]}},
            required=("action",),
        ),
        media_control,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "take_screenshot",
        "Capture all screens with mss (Pillow ImageGrab fallback) to a new PNG without overwriting. Defaults to AETHER data/screenshots; an optional .png path is accepted.",
        object_schema({"path": {"type": "string", "minLength": 1, "maxLength": 32767}}),
        take_screenshot,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "clipboard",
        "Read clipboard text or write supplied text. Registered STATE_CHANGE conservatively because write mutates state.",
        object_schema(
            {"action": {"type": "string", "enum": ["read", "write"]}, "text": {"type": "string"}},
            required=("action",),
        ),
        clipboard,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "gui_click_text",
        "Capture the screen, locate exact or normalized visible text with local RapidOCR, and click its center. Returns visible text on no-match.",
        object_schema(
            {
                "text": {"type": "string", "minLength": 1, "maxLength": 500},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.6},
            },
            required=("text",),
        ),
        gui_click_text,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "gui_type_text",
        "Type text into the currently focused GUI field with an optional per-key interval in seconds.",
        object_schema(
            {
                "text": {"type": "string", "minLength": 1, "maxLength": 10000},
                "interval": {"type": "number", "minimum": 0, "maximum": 2, "default": 0.02},
            },
            required=("text",),
        ),
        gui_type_text,
        RiskLevel.STATE_CHANGE,
    )
    registry.register(
        "gui_hotkey",
        "Press an ordered list of pyautogui key names as one keyboard shortcut, for example ['ctrl', 's'].",
        object_schema(
            {
                "keys": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 32},
                    "minItems": 1,
                    "maxItems": 8,
                }
            },
            required=("keys",),
        ),
        gui_hotkey,
        RiskLevel.STATE_CHANGE,
    )
