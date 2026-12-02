"""Chrome, YouTube, and Gmail tools.

Browser automation is deliberately optional: Chrome discovery and ordinary browser
launching use only the standard library, while Playwright is imported only when an
operation actually needs a CDP connection.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from aether.core.config import app_data_dir
from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.registry import ToolRegistry, object_schema

_CHROME_RELATIVE_EXE = Path("Google") / "Chrome" / "Application" / "chrome.exe"
_CHROME_USER_DATA_RELATIVE = Path("Google") / "Chrome" / "User Data"
_GMAIL_URL = "https://mail.google.com/mail/u/0/#inbox"
_PAGE_TIMEOUT_MS = 30_000
_SELECTOR_TIMEOUT_MS = 15_000
_NODE_VERSION = "22.16.0"
_NODE_ZIP_NAME = f"node-v{_NODE_VERSION}-win-x64.zip"
_NODE_DOWNLOAD_URL = f"https://nodejs.org/dist/v{_NODE_VERSION}/{_NODE_ZIP_NAME}"
_NODE_ZIP_SHA256 = "21c2d9735c80b8f86dab19305aa6a9f6f59bbc808f68de3eef09d5832e3bfbbd"
_NODE_LOCK = threading.Lock()
_PROFILE_MATCH_THRESHOLD = 88.0
_PROFILE_AMBIGUITY_GAP = 5.0
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChromeProfile:
    """A profile recorded in Chrome's ``Local State`` file."""

    directory: str
    name: str
    path: Path
    user_name: str = ""
    gaia_name: str = ""

    @property
    def exists(self) -> bool:
        return self.path.is_dir()

    def as_dict(self) -> dict[str, Any]:
        return {
            "directory": self.directory,
            "name": self.name,
            "path": str(self.path),
            "user_name": self.user_name,
            "gaia_name": self.gaia_name,
            "exists": self.exists,
        }


class BrowserError(RuntimeError):
    """An expected, user-actionable browser error."""


class AutomationUnavailable(BrowserError):
    """Playwright or a CDP endpoint is unavailable."""


def _chrome_user_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data).expanduser() / _CHROME_USER_DATA_RELATIVE
    return Path.home() / "AppData" / "Local" / _CHROME_USER_DATA_RELATIVE


def find_chrome_executable() -> Path | None:
    """Find Chrome on PATH or in the standard per-user/system install folders."""

    candidates: list[Path] = []
    for executable_name in ("chrome.exe", "chrome", "google-chrome", "google-chrome-stable"):
        found = shutil.which(executable_name)
        if found:
            candidates.append(Path(found))

    for variable in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432"):
        value = os.environ.get(variable)
        if value:
            candidates.append(Path(value) / _CHROME_RELATIVE_EXE)
    candidates.append(Path.home() / "AppData" / "Local" / _CHROME_RELATIVE_EXE)

    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(str(candidate))
        if key not in seen and candidate.is_file():
            return candidate
        seen.add(key)
    return None


def discover_chrome_profiles() -> list[ChromeProfile]:
    """Read profiles directly from Chrome's current ``Local State`` JSON file."""

    local_state = _chrome_user_data_dir() / "Local State"
    if not local_state.is_file():
        return []
    try:
        payload = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BrowserError(f"Could not read Chrome profile information: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("profile", {}), dict):
        raise BrowserError("Chrome's Local State file has an invalid root or profile value.")
    info_cache = payload.get("profile", {}).get("info_cache", {})
    if not isinstance(info_cache, dict):
        raise BrowserError("Chrome's Local State file has an invalid profile.info_cache value.")

    profiles: list[ChromeProfile] = []
    for directory, raw in info_cache.items():
        if not isinstance(directory, str) or not directory.strip() or not isinstance(raw, dict):
            continue
        directory = directory.strip()
        profiles.append(
            ChromeProfile(
                directory=directory,
                name=str(raw.get("name") or directory),
                path=_chrome_user_data_dir() / directory,
                user_name=str(raw.get("user_name") or ""),
                gaia_name=str(raw.get("gaia_name") or ""),
            )
        )
    return sorted(profiles, key=lambda item: (item.name.casefold(), item.directory.casefold()))


def _normalized_profile_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _profile_match_score(query: str, candidate: str) -> float:
    """Score one profile field without treating an empty field as a match."""

    folded_query = _normalized_profile_text(query)
    folded_candidate = _normalized_profile_text(candidate)
    folded_query = " ".join(
        word for word in folded_query.split() if word not in {"chrome", "profile", "account"}
    )
    folded_candidate = " ".join(
        word for word in folded_candidate.split() if word not in {"chrome", "profile", "account"}
    )
    if not folded_query or not folded_candidate:
        return 0.0
    if folded_query == folded_candidate:
        return 100.0
    try:
        from rapidfuzz import fuzz

        return max(
            float(fuzz.ratio(folded_query, folded_candidate)),
            float(fuzz.token_sort_ratio(folded_query, folded_candidate)),
        )
    except (ImportError, ModuleNotFoundError):
        return difflib.SequenceMatcher(None, folded_query, folded_candidate).ratio() * 100.0


def _profile_description(profile: ChromeProfile) -> str:
    account = f", {profile.user_name}" if profile.user_name else ""
    return f"{profile.name} ({profile.directory}{account})"


def _resolve_profile(name: str, aliases: dict[str, str] | None = None) -> ChromeProfile:
    requested = name.strip()
    aliases = aliases or {}
    if requested in aliases:
        requested = aliases[requested].strip()
    else:
        folded = _normalized_profile_text(requested)
        for alias, target in aliases.items():
            if _normalized_profile_text(alias) == folded:
                requested = target.strip()
                break

    profiles = discover_chrome_profiles()
    if not profiles:
        raise BrowserError("No Chrome profiles were found. Start Chrome and create a profile first.")

    if not requested:
        requested = "Default" if any(item.directory == "Default" for item in profiles) else profiles[0].directory
    folded = _normalized_profile_text(requested)
    exact = [
        item
        for item in profiles
        if folded
        and folded
        in {
            _normalized_profile_text(item.directory),
            _normalized_profile_text(item.name),
            _normalized_profile_text(item.user_name),
            _normalized_profile_text(item.gaia_name),
        }
    ]
    if len(exact) > 1:
        choices = ", ".join(_profile_description(item) for item in exact)
        raise BrowserError(f"Ambiguous Chrome profile {name!r}; exact matches: {choices}. Use a unique directory or email address.")
    if exact:
        profile = exact[0]
    else:
        if len(folded) < 4:
            raise BrowserError(
                f"Chrome profile query {name!r} is too short for safe fuzzy matching. "
                "Use an exact display name, directory, or email address."
            )
        ranked = sorted(
            (
                (
                    max(
                        _profile_match_score(requested, value)
                        for value in (item.directory, item.name, item.user_name, item.gaia_name)
                    ),
                    item,
                )
                for item in profiles
            ),
            key=lambda pair: (-pair[0], pair[1].name.casefold(), pair[1].directory.casefold()),
        )
        best_score = ranked[0][0]
        if best_score < _PROFILE_MATCH_THRESHOLD:
            suggestions = ", ".join(_profile_description(item) for _, item in ranked[:3])
            raise BrowserError(
                f"Unknown Chrome profile {name!r}; no confident match (best score {best_score:.1f}). "
                f"Available profiles: {suggestions}."
            )
        close = [pair for pair in ranked if best_score - pair[0] < _PROFILE_AMBIGUITY_GAP]
        if len(close) > 1:
            choices = ", ".join(f"{_profile_description(item)} [{score:.1f}]" for score, item in close[:5])
            raise BrowserError(
                f"Ambiguous Chrome profile {name!r}; close fuzzy matches: {choices}. "
                "Use an exact display name, directory, or email address."
            )
        profile = ranked[0][1]
    if not profile.path.is_dir():
        raise BrowserError(f"Chrome profile folder does not exist: {profile.path}")
    return profile


def _validate_web_url(url: str) -> str:
    value = url.strip()
    if any(character in value for character in ("\r", "\n", "\x00")):
        raise BrowserError("The URL contains invalid control characters.")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise BrowserError("Only absolute http:// and https:// URLs are supported.")
    try:
        parsed.port
    except ValueError as exc:
        raise BrowserError(f"Invalid URL port: {exc}") from exc
    return value


def _is_youtube_url(value: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(value.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.casefold().rstrip(".")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com") or host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com")


def _chrome_process_arguments(profile: ChromeProfile, url: str) -> list[str]:
    executable = find_chrome_executable()
    if executable is None:
        raise BrowserError("Google Chrome was not found on PATH or in its standard install locations.")
    return [str(executable), f"--profile-directory={profile.directory}", url]


def _spawn_detached(arguments: list[str]) -> subprocess.Popen[bytes]:
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    return subprocess.Popen(
        arguments,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )


def _open_chrome_url(profile_name: str, url: str, aliases: dict[str, str] | None = None) -> tuple[ChromeProfile, subprocess.Popen[bytes]]:
    profile = _resolve_profile(profile_name, aliases)
    return profile, _spawn_detached(_chrome_process_arguments(profile, _validate_web_url(url)))


def list_chrome_profiles(context: ToolContext) -> ToolResult:
    try:
        profiles = discover_chrome_profiles()
        aliases = dict(context.settings.chrome_profile_aliases)
        data = [dict(profile.as_dict(), aliases=[alias for alias, target in aliases.items() if target == profile.directory]) for profile in profiles]
        return ToolResult(
            success=True,
            message=f"Found {len(profiles)} Chrome profile(s).",
            data={"profiles": data, "count": len(data), "chrome_executable": str(find_chrome_executable() or "")},
        )
    except (BrowserError, OSError) as exc:
        return ToolResult.failure(str(exc))


def open_chrome(context: ToolContext, profile: str, url: str) -> ToolResult:
    try:
        validated_url = _validate_web_url(url)
        resolved, process = _open_chrome_url(profile, validated_url, context.settings.chrome_profile_aliases)
        context.log(f"Chrome launch requested for profile {resolved.name}: {validated_url}")
        return ToolResult(
            success=True,
            message=f"Chrome launch requested for {resolved.name} at {validated_url}.",
            data={"profile": resolved.directory, "profile_name": resolved.name, "url": validated_url, "pid": process.pid},
        )
    except (BrowserError, OSError) as exc:
        return ToolResult.failure(f"Could not open Chrome: {exc}")


def _system_node_executable() -> Path | None:
    for candidate in (shutil.which("node.exe"), shutil.which("node")):
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            standard = Path(base) / "nodejs" / "node.exe"
            if standard.is_file():
                return standard.resolve()
    return None


def _download_node_executable(target: Path) -> None:
    """Install only Node, not a duplicate Chromium, with a pinned SHA-256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(prefix="node-", suffix=".zip", dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            request = urllib.request.Request(_NODE_DOWNLOAD_URL, headers={"User-Agent": "AETHER/1.1"})
            with urllib.request.urlopen(request, timeout=60) as response:
                while chunk := response.read(1024 * 1024):
                    stream.write(chunk)
                    digest.update(chunk)
                    if stream.tell() > 64 * 1024 * 1024:
                        raise BrowserError("The Node.js archive exceeded the 64 MiB safety limit.")
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            stream.close()
    try:
        if digest.hexdigest() != _NODE_ZIP_SHA256:
            raise BrowserError("The downloaded Node.js archive failed SHA-256 verification.")
        with zipfile.ZipFile(temporary) as archive:
            member = f"node-v{_NODE_VERSION}-win-x64/node.exe"
            with archive.open(member) as source:
                data = source.read(128 * 1024 * 1024 + 1)
        if len(data) > 128 * 1024 * 1024:
            raise BrowserError("The extracted Node.js executable exceeded the safety limit.")
        staged = target.with_suffix(".download")
        staged.write_bytes(data)
        os.replace(staged, target)
    finally:
        temporary.unlink(missing_ok=True)


def _ensure_playwright_node() -> None:
    """Use installed Node or fetch it once; the installer stays lightweight."""
    system_node = _system_node_executable()
    if system_node is not None:
        os.environ["PLAYWRIGHT_NODEJS_PATH"] = str(system_node)
        return
    cached = app_data_dir() / "runtime" / f"node-v{_NODE_VERSION}" / "node.exe"
    with _NODE_LOCK:
        if not cached.is_file() or cached.stat().st_size == 0:
            try:
                _download_node_executable(cached)
            except Exception as exc:
                raise AutomationUnavailable(
                    f"Playwright requires Node.js. Install Node.js 22+ or allow the verified "
                    f"one-time download from {_NODE_DOWNLOAD_URL}: {exc}"
                ) from exc
    os.environ["PLAYWRIGHT_NODEJS_PATH"] = str(cached)


def _load_playwright() -> Any:
    _ensure_playwright_node()
    try:
        from playwright.sync_api import sync_playwright
    except (ImportError, ModuleNotFoundError) as exc:
        raise AutomationUnavailable(
            "Playwright is not installed. Install the optional browser automation dependency and its Chromium driver."
        ) from exc
    return sync_playwright


def _automation_user_data_dir(profile: ChromeProfile) -> Path:
    """Use a non-default data directory accepted by Chrome 136+ CDP policy."""
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile.directory).strip(".-") or "Default"
    return app_data_dir() / "ChromeAutomation" / safe_name


def _devtools_port_file(data_dir: Path) -> Path:
    return data_dir / "DevToolsActivePort"


def _read_devtools_port(path: Path) -> int | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        port = int(lines[0].strip())
        return port if 1 <= port <= 65535 else None
    except (OSError, ValueError, IndexError):
        return None


def _validate_cdp_endpoint(port: int) -> None:
    endpoint = f"http://127.0.0.1:{port}/json/version"
    with urllib.request.urlopen(endpoint, timeout=1.0) as response:
        if response.status != 200:
            raise AutomationUnavailable("The Chrome debugging endpoint returned an unexpected status.")
        payload = json.loads(response.read(64 * 1024).decode("utf-8"))
    if not isinstance(payload, dict) or "Chrome" not in str(payload.get("Browser", "")):
        raise AutomationUnavailable("The debugging endpoint is not a supported Chrome instance.")
    websocket = str(payload.get("webSocketDebuggerUrl", ""))
    parsed = urllib.parse.urlsplit(websocket)
    if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port != port:
        raise AutomationUnavailable("The Chrome debugging WebSocket failed loopback identity validation.")


def _wait_for_cdp(data_dir: Path, process: subprocess.Popen[bytes], timeout: float = 20.0) -> int:
    deadline = time.monotonic() + timeout
    port_file = _devtools_port_file(data_dir)
    try:
        initial_signature = port_file.stat().st_mtime_ns
    except OSError:
        initial_signature = None
    last_error = "DevToolsActivePort was not created"
    while time.monotonic() < deadline:
        try:
            signature = port_file.stat().st_mtime_ns
            port = _read_devtools_port(port_file)
            # A running automation instance can be reused when a second Chrome
            # launcher exits. A new instance must update the port file first.
            if port is not None and (signature != initial_signature or process.poll() is not None):
                _validate_cdp_endpoint(port)
                return port
        except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError, AutomationUnavailable) as exc:
            last_error = str(exc)
        time.sleep(0.15)
    raise AutomationUnavailable(
        f"Chrome did not expose a verified CDP endpoint within 20 seconds ({last_error}). "
        f"Close Chrome windows using {data_dir} and retry."
    )


@contextmanager
def _cdp_browser(profile_name: str, aliases: dict[str, str] | None = None) -> Iterator[tuple[Any, ChromeProfile]]:
    """Launch or reuse an isolated Chrome automation profile with verified CDP.

    Chrome 136+ intentionally rejects debugging on its default data directory.
    AETHER therefore uses a dedicated profile; Gmail sign-in is separate and is
    never copied from the user's everyday Chrome profile.
    """

    sync_playwright = _load_playwright()
    profile = _resolve_profile(profile_name, aliases)
    executable = find_chrome_executable()
    if executable is None:
        raise AutomationUnavailable("Google Chrome was not found.")
    data_dir = _automation_user_data_dir(profile)
    data_dir.mkdir(parents=True, exist_ok=True)
    arguments = [
        str(executable),
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={data_dir}",
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
        "about:blank",
    ]
    process = subprocess.Popen(
        arguments,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    browser: Any = None
    owns_browser = False
    try:
        port = _wait_for_cdp(data_dir, process)
        owns_browser = process.poll() is None
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=_PAGE_TIMEOUT_MS)
            yield browser, profile
    except AutomationUnavailable:
        raise
    except Exception as exc:
        raise AutomationUnavailable(
            f"Could not automate the dedicated Chrome profile at {data_dir}: {exc}. "
            "For Gmail, sign in manually in that Chrome window and retry; your everyday Chrome account is not copied."
        ) from exc
    finally:
        if browser is not None and owns_browser:
            try:
                browser.close()
            except Exception:
                _LOGGER.debug("Chrome CDP browser close failed during cleanup.", exc_info=True)
        if owns_browser and process.poll() is None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()


def _first_visible(page: Any, selectors: list[str], timeout_ms: int = _SELECTOR_TIMEOUT_MS) -> Any:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for selector in selectors:
            try:
                locator = page.locator(selector)
                for index in range(min(locator.count(), 20)):
                    candidate = locator.nth(index)
                    if candidate.is_visible():
                        return candidate
            except Exception:
                continue
        page.wait_for_timeout(200)
    raise BrowserError(f"Required browser element was not visible. Tried: {', '.join(selectors)}")


def _new_or_existing_page(browser: Any, url_prefix: str = "") -> Any:
    if browser.contexts:
        context = browser.contexts[0]
        if url_prefix:
            for page in reversed(context.pages):
                if page.url.startswith(url_prefix):
                    return page
        if context.pages:
            return context.pages[-1]
        return context.new_page()
    return browser.new_page()


def play_youtube(context: ToolContext, profile: str, query: str) -> ToolResult:
    value = query.strip()
    if not value:
        return ToolResult.failure("A YouTube URL or search query is required.")
    if _is_youtube_url(value):
        try:
            resolved, process = _open_chrome_url(profile, _validate_web_url(value), context.settings.chrome_profile_aliases)
            return ToolResult(
                success=True,
                message=f"Opened the requested YouTube URL in {resolved.name}; playback remains subject to browser autoplay policy.",
                data={"profile": resolved.directory, "url": value, "pid": process.pid, "direct_url": True, "fallback": False},
            )
        except (BrowserError, OSError) as exc:
            return ToolResult.failure(f"Could not open YouTube: {exc}")

    search_url = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": value})
    click_completed = False
    try:
        with _cdp_browser(profile, context.settings.chrome_profile_aliases) as (browser, resolved):
            page = _new_or_existing_page(browser)
            page.set_default_timeout(_PAGE_TIMEOUT_MS)
            page.goto(search_url, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT_MS)
            result = _first_visible(
                page,
                ["ytd-video-renderer a#video-title[href*='/watch']", "a#video-title[href*='/watch']"],
                20_000,
            )
            title = (result.get_attribute("title") or result.inner_text() or value).strip()
            href = result.get_attribute("href") or ""
            video_url = urllib.parse.urljoin("https://www.youtube.com", href)
            result.click()
            click_completed = True
            try:
                page.wait_for_url(re.compile(r"[?&]v="), timeout=10_000)
            except Exception:
                if "watch" not in page.url:
                    raise BrowserError("The first result was clicked, but YouTube did not open a video page.")
            context.log(f"Opened first YouTube result for {value!r}: {title}")
            return ToolResult(
                success=True,
                message=f"Opened the first YouTube result: {title}. Playback remains subject to autoplay policy.",
                data={"profile": resolved.directory, "query": value, "video_title": title, "video_url": video_url or page.url, "fallback": False},
            )
    except (AutomationUnavailable, BrowserError, OSError) as exc:
        # A search-results fallback is explicit and is used only when automation
        # could not select a result; it is never reported as successful playback.
        if click_completed:
            return ToolResult.failure(
                f"The YouTube result was clicked, but navigation could not be confirmed. Check the browser before retrying: {exc}",
                query=value,
                fallback=False,
            )
        try:
            resolved, process = _open_chrome_url(profile, search_url, context.settings.chrome_profile_aliases)
        except (BrowserError, OSError) as launch_exc:
            return ToolResult.failure(f"YouTube automation failed ({exc}); the search fallback also failed: {launch_exc}")
        return ToolResult(
            success=True,
            message=f"YouTube automation was unavailable ({exc}). Opened search results instead; no video was selected automatically.",
            data={"profile": resolved.directory, "query": value, "url": search_url, "pid": process.pid, "fallback": True, "automation_error": str(exc)},
        )
    except Exception as exc:
        return ToolResult.failure(f"YouTube automation failed without selecting a fallback: {exc}")


def _goto_gmail(page: Any) -> None:
    if not page.url.startswith("https://mail.google.com/"):
        page.goto(_GMAIL_URL, wait_until="domcontentloaded", timeout=_PAGE_TIMEOUT_MS)
    try:
        _first_visible(
            page,
            ["div[role='button'][gh='cm']", "div[role='button'][aria-label='Compose']", "button[aria-label='Compose']"],
            20_000,
        )
    except BrowserError as exc:
        if "accounts.google.com" in page.url or page.locator("input[type='email']").count():
            raise BrowserError("Gmail is not signed in in this Chrome profile. Sign in and try again.") from exc
        raise BrowserError("Gmail did not load its mailbox UI. Check the account, network, and Gmail layout.") from exc


def _visible_rows(page: Any) -> list[Any]:
    rows = page.locator("tr.zA")
    return [rows.nth(index) for index in range(min(rows.count(), 100)) if rows.nth(index).is_visible()]


def _safe_text(locator: Any) -> str:
    try:
        return " ".join(locator.inner_text(timeout=1_000).split())
    except Exception:
        return ""


def _safe_attribute(locator: Any, name: str) -> str:
    try:
        return locator.get_attribute(name, timeout=1_000) or ""
    except Exception:
        return ""


def _search_gmail(page: Any, query: str) -> None:
    if not query:
        return
    search = _first_visible(page, ["input[aria-label='Search mail']", "input[name='q']"])
    search.fill(query)
    search.press("Enter")
    try:
        page.wait_for_url(re.compile(r"#search/"), timeout=10_000)
    except Exception:
        page.wait_for_timeout(1_500)


def email_read(context: ToolContext, profile: str, query: str = "", limit: int = 10) -> ToolResult:
    if not 1 <= limit <= 50:
        return ToolResult.failure("limit must be between 1 and 50.")
    try:
        with _cdp_browser(profile, context.settings.chrome_profile_aliases) as (browser, resolved):
            page = _new_or_existing_page(browser, "https://mail.google.com/")
            page.set_default_timeout(_PAGE_TIMEOUT_MS)
            _goto_gmail(page)
            _search_gmail(page, query.strip())
            page.wait_for_timeout(1_000)
            rows = _visible_rows(page)
            if not rows:
                # Compose still proves the mailbox UI loaded, so zero rows is a
                # legitimate empty result rather than a claimed read failure.
                _first_visible(page, ["div[role='button'][gh='cm']", "div[role='button'][aria-label='Compose']"], 5_000)
            messages: list[dict[str, Any]] = []
            for row in rows[:limit]:
                sender_node = row.locator("span[email]").first
                sender_email = _safe_attribute(sender_node, "email")
                sender_name = _safe_text(row.locator(".yX .yP, .yW span[email], .yX span").first)
                subject = _safe_text(row.locator("span.bog, .y6 span").first)
                snippet = _safe_text(row.locator(".y2").first)
                date_node = row.locator(".xW span[title], .xW span").first
                messages.append(
                    {
                        "sender": sender_name,
                        "sender_email": sender_email,
                        "subject": subject,
                        "snippet": snippet,
                        "date": _safe_attribute(date_node, "title") or _safe_text(date_node),
                        "unread": "zE" in _safe_attribute(row, "class").split(),
                    }
                )
            return ToolResult(
                success=True,
                message=f"Read {len(messages)} visible Gmail conversation(s).",
                data={"profile": resolved.directory, "query": query, "count": len(messages), "messages": messages},
            )
    except (BrowserError, OSError) as exc:
        return ToolResult.failure(f"Could not read Gmail: {exc}")
    except Exception as exc:
        return ToolResult.failure(f"Could not read Gmail because its UI changed or automation failed: {exc}")


def _parse_recipients(value: str) -> tuple[str, list[str]]:
    if any(character in value for character in ("\r", "\n", "\x00")):
        raise BrowserError("Recipients cannot contain newlines or NUL characters.")
    parsed = getaddresses([value])
    addresses: list[str] = []
    formatted: list[str] = []
    for display_name, address in parsed:
        address = address.strip()
        if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", address):
            raise BrowserError(f"Invalid recipient address: {address or value!r}.")
        addresses.append(address)
        formatted.append(f"{display_name} <{address}>" if display_name else address)
    if not addresses:
        raise BrowserError("At least one valid recipient is required.")
    return ", ".join(formatted), addresses


def _visible_compose_dialog(page: Any) -> Any:
    deadline = time.monotonic() + _SELECTOR_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        dialogs = page.locator("div[role='dialog']")
        for index in range(dialogs.count() - 1, -1, -1):
            dialog = dialogs.nth(index)
            if dialog.is_visible() and dialog.locator("input[name='subjectbox'], input[aria-label='Subject']").count():
                return dialog
        page.wait_for_timeout(200)
    raise BrowserError("The Gmail compose window did not appear.")


def _fill_compose(dialog: Any, recipients: str, subject: str, body: str) -> None:
    to_field = _first_visible(
        dialog,
        ["textarea[name='to']", "input[name='to']", "input[aria-label='To recipients']", "textarea[aria-label='To']"],
    )
    to_field.fill(recipients)
    to_field.press("Tab")
    subject_field = _first_visible(dialog, ["input[name='subjectbox']", "input[aria-label='Subject']"])
    subject_field.fill(subject)
    body_field = _first_visible(
        dialog,
        ["div[aria-label='Message Body'][contenteditable='true']", "div[role='textbox'][aria-label*='Message Body']"],
    )
    body_field.fill(body)


def email_draft(context: ToolContext, profile: str, to: str, subject: str, body: str) -> ToolResult:
    try:
        formatted_recipients, addresses = _parse_recipients(to)
        context.log(f"Preparing a Gmail draft for exact recipients: {', '.join(addresses)}")
        with _cdp_browser(profile, context.settings.chrome_profile_aliases) as (browser, resolved):
            page = _new_or_existing_page(browser, "https://mail.google.com/")
            page.set_default_timeout(_PAGE_TIMEOUT_MS)
            _goto_gmail(page)
            compose = _first_visible(
                page,
                ["div[role='button'][gh='cm']", "div[role='button'][aria-label='Compose']", "button[aria-label='Compose']"],
            )
            compose.click()
            dialog = _visible_compose_dialog(page)
            _fill_compose(dialog, formatted_recipients, subject, body)
            close = _first_visible(
                dialog,
                ["img[aria-label='Save & close']", "div[aria-label='Save & close']", "button[aria-label='Save & close']", "[data-tooltip='Save & close']"],
            )
            close.click()
            try:
                dialog.wait_for(state="hidden", timeout=10_000)
            except Exception as exc:
                raise BrowserError("The compose window did not close; Gmail may or may not have saved the draft. Check Drafts before retrying.") from exc
            context.log(f"Gmail draft saved for exact recipients: {', '.join(addresses)}; subject: {subject}")
            return ToolResult(
                success=True,
                message=f"Saved a Gmail draft to {', '.join(addresses)}. Nothing was sent.",
                data={"profile": resolved.directory, "recipients": addresses, "subject": subject, "sent": False, "draft_saved": True},
            )
    except (BrowserError, OSError) as exc:
        return ToolResult.failure(f"Could not save Gmail draft: {exc}")
    except Exception as exc:
        return ToolResult.failure(f"Could not save Gmail draft because its UI changed or automation failed: {exc}")


def _open_matching_conversation(page: Any, subject_contains: str) -> str:
    needle = subject_contains.casefold()
    current_subject = page.locator("h2.hP, h2[aria-label]").first
    subject = _safe_text(current_subject)
    if subject and needle in subject.casefold() and current_subject.is_visible():
        return subject

    _search_gmail(page, subject_contains)
    page.wait_for_timeout(1_000)
    for row in _visible_rows(page):
        candidate = _safe_text(row.locator("span.bog, .y6 span").first)
        if needle in candidate.casefold():
            row.click()
            opened = _first_visible(page, ["h2.hP", "h2[aria-label]"], 15_000)
            opened_subject = _safe_text(opened)
            if needle not in opened_subject.casefold():
                raise BrowserError("Gmail opened a conversation whose subject did not match; no reply was sent.")
            return opened_subject
    raise BrowserError(f"No visible Gmail conversation matched subject text {subject_contains!r}; no reply was sent.")


def _conversation_recipients(page: Any) -> list[str]:
    addresses: list[str] = []
    try:
        nodes = page.locator("div.adn.ads span.gD[email], div.adn.ads span[email]")
        for index in range(nodes.count()):
            node = nodes.nth(index)
            if node.is_visible():
                address = _safe_attribute(node, "email").strip()
                if address and (not addresses or addresses[-1] != address):
                    addresses.append(address)
    except Exception:
        _LOGGER.debug("Could not enumerate Gmail conversation recipients.", exc_info=True)
        return []
    # A normal Gmail Reply targets the sender of the latest expanded message,
    # not every participant returned by the conversation history.
    return addresses[-1:]


def _reply_recipients(page: Any) -> list[str]:
    """Read the actual recipients in Gmail's open reply editor before Send."""
    addresses: list[str] = []
    nodes = page.locator("span.vN[email], span.vR[email], textarea[name='to'], input[name='to']")
    for index in range(nodes.count()):
        node = nodes.nth(index)
        if not node.is_visible():
            continue
        address = _safe_attribute(node, "email").strip()
        if not address:
            address = _safe_attribute(node, "value").strip()
        if address and address not in addresses:
            addresses.append(address)
    return addresses


def email_send_reply(context: ToolContext, profile: str, to: str, subject_contains: str, body: str) -> ToolResult:
    if not subject_contains.strip():
        return ToolResult.failure("subject_contains cannot be empty; no reply was sent.")
    if not body.strip():
        return ToolResult.failure("A non-empty reply body is required; no reply was sent.")
    try:
        _formatted, expected_recipients = _parse_recipients(to)
        if len(expected_recipients) != 1:
            return ToolResult.failure("A reply requires exactly one expected recipient; no reply was sent.")
        with _cdp_browser(profile, context.settings.chrome_profile_aliases) as (browser, resolved):
            page = _new_or_existing_page(browser, "https://mail.google.com/")
            page.set_default_timeout(_PAGE_TIMEOUT_MS)
            _goto_gmail(page)
            subject = _open_matching_conversation(page, subject_contains.strip())
            recipients = _conversation_recipients(page)
            reply = _first_visible(
                page,
                ["div[role='button'][aria-label='Reply']", "button[aria-label='Reply']", "[data-tooltip='Reply']", "span[role='link'][aria-label='Reply']"],
            )
            reply.click()
            reply_body = _first_visible(
                page,
                ["div[aria-label='Message Body'][contenteditable='true']", "div[role='textbox'][aria-label*='Message Body']"],
            )
            reply_body.fill(body)
            actual_recipients = _reply_recipients(page)
            if actual_recipients != expected_recipients:
                return ToolResult.failure(
                    "Gmail's actual reply recipients did not exactly match the approved recipient; no reply was sent.",
                    error="recipient_mismatch",
                    profile=resolved.directory,
                    subject=subject,
                    expected_recipients=expected_recipients,
                    actual_recipients=actual_recipients,
                    send_confirmed=False,
                )
            context.log(f"Sending Gmail reply for {subject!r} to verified recipient: {expected_recipients[0]}")
            send = _first_visible(
                page,
                ["div[role='button'][aria-label^='Send']", "button[aria-label^='Send']", "[data-tooltip^='Send']"],
            )
            send.click()
            confirmed = False
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    notices = page.locator(".bAq, [role='alert']")
                    for index in range(notices.count()):
                        if "message sent" in _safe_text(notices.nth(index)).casefold():
                            confirmed = True
                            break
                    if confirmed:
                        break
                    if not send.is_visible() and not reply_body.is_visible():
                        confirmed = True
                        break
                except Exception:
                    _LOGGER.debug("Gmail send-confirmation poll failed; retrying until timeout.", exc_info=True)
                page.wait_for_timeout(250)
            if not confirmed:
                return ToolResult.failure(
                    "Send was clicked, but Gmail did not confirm the reply. Check the conversation and Sent before retrying.",
                    profile=resolved.directory,
                    subject=subject,
                    recipients=recipients,
                    send_confirmed=False,
                )
            context.log(f"Gmail confirmed reply sent for {subject!r}.")
            return ToolResult(
                success=True,
                message=f"Gmail confirmed that the reply to {subject!r} was sent.",
                data={"profile": resolved.directory, "subject": subject, "recipients": recipients, "send_confirmed": True},
            )
    except (BrowserError, OSError) as exc:
        return ToolResult.failure(f"Could not send Gmail reply: {exc}")
    except Exception as exc:
        return ToolResult.failure(f"Gmail reply automation failed; sending is unconfirmed. Check Gmail before retrying: {exc}")


def register_tools(registry: ToolRegistry) -> None:
    registry.register(
        "list_chrome_profiles",
        "List Chrome profiles from the current user's Local State file, including configured aliases.",
        object_schema(),
        list_chrome_profiles,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "open_chrome",
        "Open an absolute HTTP(S) URL in a discovered Chrome profile. This cannot send email.",
        object_schema(
            {
                "profile": {"type": "string", "minLength": 1, "description": "Profile directory, display name, or configured alias."},
                "url": {"type": "string", "minLength": 1, "description": "Absolute http:// or https:// URL."},
            },
            ("profile", "url"),
        ),
        open_chrome,
        RiskLevel.STATE_CHANGE,
        ("chrome",),
    )
    registry.register(
        "play_youtube",
        "Open a direct YouTube URL or use Playwright CDP to select the first search result; explicitly falls back to search only when automation is unavailable.",
        object_schema(
            {
                "profile": {"type": "string", "minLength": 1},
                "query": {"type": "string", "minLength": 1, "description": "YouTube URL or search text."},
            },
            ("profile", "query"),
        ),
        play_youtube,
        RiskLevel.STATE_CHANGE,
        ("youtube",),
    )
    registry.register(
        "email_read",
        "Read visible Gmail conversation metadata through a separately launched Chrome CDP session. Never sends mail.",
        object_schema(
            {
                "profile": {"type": "string", "minLength": 1},
                "query": {"type": "string", "default": "", "description": "Gmail search query; empty reads the inbox."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            ("profile",),
        ),
        email_read,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "email_draft",
        "Create and close a Gmail compose window to save a draft. This tool has no send capability.",
        object_schema(
            {
                "profile": {"type": "string", "minLength": 1},
                "to": {"type": "string", "minLength": 3, "description": "Comma-separated exact recipient addresses."},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            ("profile", "to", "subject", "body"),
        ),
        email_draft,
        RiskLevel.STATE_CHANGE,
        ("gmail_draft",),
    )
    registry.register(
        "email_send_reply",
        "Find a visible/open Gmail conversation by subject, verify its actual reply address exactly matches 'to', fill its reply, click Send, and require Gmail confirmation. This is the only email tool that can send.",
        object_schema(
            {
                "profile": {"type": "string", "minLength": 1},
                "to": {"type": "string", "minLength": 3, "description": "The one exact expected reply address; verified again immediately before Send."},
                "subject_contains": {"type": "string", "minLength": 1},
                "body": {"type": "string", "minLength": 1},
            },
            ("profile", "to", "subject_contains", "body"),
        ),
        email_send_reply,
        RiskLevel.DESTRUCTIVE,
        ("gmail_send",),
    )
