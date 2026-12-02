from __future__ import annotations

import json
from pathlib import Path

import pytest

from aether.tools import browser_tools
from aether.tools.browser_tools import (
    BrowserError,
    ChromeProfile,
    _automation_user_data_dir,
    _chrome_process_arguments,
    _chrome_user_data_dir,
    _ensure_playwright_node,
    _is_youtube_url,
    _resolve_profile,
    _validate_cdp_endpoint,
    _validate_web_url,
    discover_chrome_profiles,
    find_chrome_executable,
    open_chrome,
)


def chrome_user_data(tmp_path: Path) -> Path:
    return tmp_path / "Google" / "Chrome" / "User Data"


def write_local_state(tmp_path: Path, payload: object) -> Path:
    user_data = chrome_user_data(tmp_path)
    user_data.mkdir(parents=True, exist_ok=True)
    path = user_data / "Local State"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_chrome_user_data_dir_uses_local_app_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert _chrome_user_data_dir() == chrome_user_data(tmp_path)


def test_discover_chrome_profiles_parses_local_state_and_sorts_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    user_data = chrome_user_data(tmp_path)
    (user_data / "Default").mkdir(parents=True)
    (user_data / "Profile 2").mkdir()
    write_local_state(
        tmp_path,
        {
            "profile": {
                "info_cache": {
                    "Profile 2": {
                        "name": "Zed",
                        "user_name": "zed@example.com",
                        "gaia_name": "Zed Example",
                    },
                    "Default": {"name": "Alice", "user_name": "alice@example.com"},
                    " ": {"name": "ignored"},
                    "Profile 9": "invalid entry",
                }
            }
        },
    )

    profiles = discover_chrome_profiles()

    assert [profile.name for profile in profiles] == ["Alice", "Zed"]
    alice, zed = profiles
    assert alice.directory == "Default"
    assert alice.path == user_data / "Default"
    assert alice.user_name == "alice@example.com"
    assert alice.exists
    assert zed.gaia_name == "Zed Example"
    assert zed.as_dict() == {
        "directory": "Profile 2",
        "name": "Zed",
        "path": str(user_data / "Profile 2"),
        "user_name": "zed@example.com",
        "gaia_name": "Zed Example",
        "exists": True,
    }


def test_profile_name_defaults_to_directory_and_existence_is_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    write_local_state(
        tmp_path, {"profile": {"info_cache": {"Profile 7": {}}}}
    )

    profile = discover_chrome_profiles()[0]

    assert profile.name == "Profile 7"
    assert not profile.exists


def test_missing_local_state_returns_no_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert discover_chrome_profiles() == []


def test_malformed_local_state_raises_browser_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    user_data = chrome_user_data(tmp_path)
    user_data.mkdir(parents=True)
    (user_data / "Local State").write_text("{broken", encoding="utf-8")

    with pytest.raises(BrowserError, match="Could not read Chrome profile"):
        discover_chrome_profiles()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"profile": []},
        {"profile": {"info_cache": []}},
    ],
)
def test_invalid_local_state_shapes_raise_browser_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    write_local_state(tmp_path, payload)

    with pytest.raises(BrowserError, match="Local State"):
        discover_chrome_profiles()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com/path?q=1", "https://example.com/path?q=1"),
        ("  http://localhost:8080/a  ", "http://localhost:8080/a"),
        ("HTTPS://Example.COM", "HTTPS://Example.COM"),
    ],
)
def test_web_url_validation_accepts_absolute_http_urls(raw: str, expected: str) -> None:
    assert _validate_web_url(raw) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "example.com",
        "/relative/path",
        "file:///C:/Windows/system.ini",
        "javascript:alert(1)",
        "ftp://example.com/file",
        "https:///missing-host",
        "https://example.com:invalid/",
        "https://example.com/\nInjected: value",
        "https://example.com/\x00",
    ],
)
def test_web_url_validation_rejects_unsupported_or_ambiguous_urls(url: str) -> None:
    with pytest.raises(BrowserError):
        _validate_web_url(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://youtu.be/abc", True),
        ("https://youtube.com/watch?v=abc", True),
        ("https://music.youtube.com/watch?v=abc", True),
        ("https://youtube-nocookie.com/embed/abc", True),
        ("https://www.youtube-nocookie.com/embed/abc", True),
        ("https://youtube.com.evil.example/watch", False),
        ("https://notyoutube.com/watch", False),
        ("file://youtube.com/watch", False),
        ("not a url", False),
    ],
)
def test_youtube_host_matching_rejects_lookalike_domains(url: str, expected: bool) -> None:
    assert _is_youtube_url(url) is expected


def test_resolve_profile_matches_alias_directory_and_display_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = ChromeProfile("Default", "Personal", tmp_path / "Default", "me@example.com")
    work = ChromeProfile("Profile 1", "Work", tmp_path / "Profile 1", "work@example.com")
    default.path.mkdir()
    work.path.mkdir()
    monkeypatch.setattr(browser_tools, "discover_chrome_profiles", lambda: [default, work])

    assert _resolve_profile("", {}) == default
    assert _resolve_profile("WORK", {}) == work
    assert _resolve_profile("business", {"Business": "Profile 1"}) == work
    assert _resolve_profile("me@example.com", {}) == default


def test_resolve_profile_rejects_unknown_and_missing_profile_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = ChromeProfile("Default", "Personal", tmp_path / "Default")
    missing = ChromeProfile("Profile 1", "Missing", tmp_path / "Profile 1")
    existing.path.mkdir()
    monkeypatch.setattr(browser_tools, "discover_chrome_profiles", lambda: [existing, missing])

    with pytest.raises(BrowserError, match="Unknown Chrome profile"):
        _resolve_profile("unknown", {})
    with pytest.raises(BrowserError, match="folder does not exist"):
        _resolve_profile("Missing", {})


def test_find_chrome_executable_and_process_arguments_use_discovered_temp_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = (
        tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"synthetic executable fixture; never executed")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(browser_tools.shutil, "which", lambda name: None)

    assert find_chrome_executable() == executable
    profile = ChromeProfile("Default", "Personal", tmp_path / "Default")
    assert _chrome_process_arguments(profile, "https://example.com") == [
        str(executable),
        "--profile-directory=Default",
        "https://example.com",
    ]


def test_open_chrome_rejects_invalid_url_before_any_launch(
    make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        browser_tools,
        "_open_chrome_url",
        lambda *args: (_ for _ in ()).throw(AssertionError("launch must not run")),
    )

    result = open_chrome(make_context(), "Default", "file:///C:/secret.txt")

    assert not result.success
    assert "Only absolute http:// and https://" in result.message


def test_short_or_substring_profile_queries_do_not_fuzzy_resolve_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default = ChromeProfile("Default", "Personal", tmp_path / "Default")
    default.path.mkdir()
    monkeypatch.setattr(browser_tools, "discover_chrome_profiles", lambda: [default])

    for query in ("d", "fault"):
        with pytest.raises(BrowserError):
            _resolve_profile(query, {})


def test_automation_profile_is_isolated_and_cdp_identity_is_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
    profile = ChromeProfile("Profile 1", "Work", tmp_path / "Profile 1")
    data_dir = _automation_user_data_dir(profile)

    assert data_dir == tmp_path / "ChromeAutomation" / "Profile-1"
    payload = json.dumps({"Browser": "Chrome/136.0", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}).encode()

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit: int) -> bytes:
            return payload

    monkeypatch.setattr(browser_tools.urllib.request, "urlopen", lambda endpoint, timeout: Response())
    _validate_cdp_endpoint(9222)


def test_playwright_uses_existing_node_without_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "node.exe"
    executable.write_bytes(b"not executed")
    monkeypatch.setattr(browser_tools, "_system_node_executable", lambda: executable)
    monkeypatch.delenv("PLAYWRIGHT_NODEJS_PATH", raising=False)

    _ensure_playwright_node()

    assert browser_tools.os.environ["PLAYWRIGHT_NODEJS_PATH"] == str(executable)
