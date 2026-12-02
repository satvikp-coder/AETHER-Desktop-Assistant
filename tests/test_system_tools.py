from __future__ import annotations

import os
import struct
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aether.core.config import Settings
from aether.tools import system_tools
from aether.tools.system_tools import (
    _cleanup_roots,
    _deduplicate_paths,
    _read_recycle_original_path,
    _scan_tree,
    _validate_cleanup_target,
    analyze_cleanup,
    cleanup_files,
)


def set_age(path: Path, seconds: float) -> None:
    timestamp = time.time() - seconds
    os.utime(path, (timestamp, timestamp))


def finding_by_name(result, name: str):
    findings = result.data["safe_to_delete"] + result.data["needs_review"]
    return next(item for item in findings if Path(item["path"]).name == name)


def test_cleanup_analysis_categorizes_temp_duplicates_large_and_old_installers_without_deletion(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_temp = tmp_path / "user-temp"
    windows_temp = tmp_path / "windows-temp"
    downloads = tmp_path / "downloads"
    user_temp.mkdir()
    windows_temp.mkdir()
    downloads.mkdir()

    old_temp = user_temp / "old.tmp"
    old_temp.write_bytes(b"old")
    set_age(old_temp, 25 * 60 * 60)
    fresh_temp = user_temp / "fresh.tmp"
    fresh_temp.write_bytes(b"new")
    old_windows_temp = windows_temp / "old-windows.tmp"
    old_windows_temp.write_bytes(b"windows")
    set_age(old_windows_temp, 8 * 24 * 60 * 60)

    kept = downloads / "kept.txt"
    kept.write_bytes(b"same-content")
    set_age(kept, 200)
    duplicate = downloads / "duplicate.txt"
    duplicate.write_bytes(b"same-content")
    set_age(duplicate, 100)
    same_size_but_unique = downloads / "unique.txt"
    same_size_but_unique.write_bytes(b"diff-content")
    old_installer = downloads / "old-installer.EXE"
    old_installer.write_bytes(b"installer")
    set_age(old_installer, 31 * 24 * 60 * 60)
    large = downloads / "large.bin"
    large.write_bytes(b"1234567890123456789012345")
    ordinary = downloads / "ordinary.txt"
    ordinary.write_bytes(b"ok")

    monkeypatch.setattr(system_tools, "_temporary_root", lambda: user_temp)
    monkeypatch.setattr(system_tools, "_windows_temp_root", lambda: windows_temp)
    monkeypatch.setattr(system_tools, "_windows_update_download_root", lambda: tmp_path / "absent-update-cache")
    monkeypatch.setattr(system_tools, "_chrome_cache_roots", lambda settings: [])
    monkeypatch.setattr(system_tools, "_recycle_roots", list)
    monkeypatch.setattr(system_tools, "_downloads_root", lambda: downloads)
    monkeypatch.setattr(system_tools, "_LARGE_FILE_BYTES", 20)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    result = analyze_cleanup(context=make_context())

    assert result.success
    assert result.data["summary"]["analysis_only"] is True
    assert result.data["summary"]["safe_to_delete_files"] == 2
    assert result.data["summary"]["needs_review_files"] == 3
    assert result.data["summary"]["scanned_files"] == len(before)
    assert result.data["errors"] == []
    safe_names = {Path(item["path"]).name for item in result.data["safe_to_delete"]}
    review_names = {Path(item["path"]).name for item in result.data["needs_review"]}
    assert safe_names == {"old.tmp", "old-windows.tmp"}
    assert review_names == {"duplicate.txt", "old-installer.EXE", "large.bin"}
    assert "fresh.tmp" not in safe_names
    duplicate_finding = finding_by_name(result, "duplicate.txt")
    assert duplicate_finding["duplicate_of"] == str(kept)
    assert len(duplicate_finding["blake2_256"]) == 64
    assert "Confirmed duplicate" in duplicate_finding["reason"]
    assert "30 days old" in finding_by_name(result, "old-installer.EXE")["reason"]
    assert "Large Downloads file" in finding_by_name(result, "large.bin")["reason"]
    assert {path: path.read_bytes() for path in before} == before


def test_cleanup_analysis_includes_chrome_cache_as_safe_and_deduplicates_overlapping_roots(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "Cache"
    cache.mkdir()
    cached = cache / "cached.bin"
    cached.write_bytes(b"cache")
    # Older than zero for the cache tier but newer than the 24-hour generic
    # temp tier; this also avoids clock-resolution races on fast CI runners.
    set_age(cached, 2 * 60 * 60)
    monkeypatch.setattr(system_tools, "_temporary_root", lambda: tmp_path)
    monkeypatch.setattr(system_tools, "_windows_temp_root", lambda: tmp_path / "absent")
    monkeypatch.setattr(system_tools, "_windows_update_download_root", lambda: tmp_path / "absent-update-cache")
    monkeypatch.setattr(system_tools, "_chrome_cache_roots", lambda settings: [cache, cache])
    monkeypatch.setattr(system_tools, "_recycle_roots", list)
    monkeypatch.setattr(system_tools, "_downloads_root", lambda: tmp_path / "no-downloads")

    result = analyze_cleanup(context=make_context())

    findings = [item for item in result.data["safe_to_delete"] if Path(item["path"]) == cached]
    assert len(findings) == 1
    assert "Chrome profile cache file" in findings[0]["reason"]
    assert cached.exists()


def test_duplicate_scan_records_hash_errors_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = system_tools._FileRecord(tmp_path / "a", 3, 1.0)
    second = system_tools._FileRecord(tmp_path / "b", 3, 2.0)
    third = system_tools._FileRecord(tmp_path / "c", 3, 3.0)
    errors: list[str] = []

    def fake_hash(record) -> str:
        if record == first:
            raise OSError("changed during scan")
        return "same-digest"

    monkeypatch.setattr(system_tools, "_hash_file", fake_hash)

    duplicates, capped = system_tools._duplicate_records([first, second, third], errors)

    assert not capped
    assert duplicates == {os.path.normcase(str(third.path)): (second.path, "same-digest")}
    assert len(errors) == 1
    assert "changed during scan" in errors[0]


def test_scan_tree_honors_file_and_depth_limits(tmp_path: Path) -> None:
    (tmp_path / "one.txt").write_text("1", encoding="utf-8")
    (tmp_path / "two.txt").write_text("2", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "three.txt").write_text("3", encoding="utf-8")

    capped = _scan_tree(tmp_path, file_limit=1)
    shallow = _scan_tree(tmp_path, depth_limit=0)

    assert capped.accessible
    assert capped.truncated
    assert len(capped.files) == 1
    assert capped.total_bytes == 1
    assert shallow.truncated
    assert {record.path.name for record in shallow.files} == {"one.txt", "two.txt"}


def test_recycle_bin_version_two_metadata_decodes_original_path(tmp_path: Path) -> None:
    metadata = tmp_path / "$Iexample.txt"
    original = "C:\\Users\\Example\\Documents\\雪.txt"
    encoded = (original + "\x00").encode("utf-16-le")
    metadata.write_bytes(struct.pack("<QQQI", 2, 123, 0, len(original) + 1) + encoded)

    assert _read_recycle_original_path(metadata) == original


@pytest.mark.parametrize("contents", [b"", struct.pack("<Q", 2) + b"short"])
def test_recycle_bin_malformed_metadata_returns_none(tmp_path: Path, contents: bytes) -> None:
    metadata = tmp_path / "$Ibroken"
    metadata.write_bytes(contents)

    assert _read_recycle_original_path(metadata) is None


def test_deduplicate_paths_normalizes_environment_and_redundant_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AETHER_CLEAN_ROOT", str(tmp_path))

    paths = _deduplicate_paths(
        [tmp_path / "folder" / ".." / "file", Path("$AETHER_CLEAN_ROOT/file")]
    )

    assert paths == [Path(os.path.abspath(str(tmp_path / "file")))]


def test_cleanup_roots_allow_only_scoped_locations_and_windows_temp_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    windows = tmp_path / "Windows"
    program_files = tmp_path / "Program Files"
    user_temp = tmp_path / "user-temp"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("TEMP", str(user_temp))
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.setenv("SystemRoot", str(windows))
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.setattr(system_tools, "_chrome_cache_roots", lambda settings: [])

    roots = _cleanup_roots(Settings())

    assert roots == _deduplicate_paths(
        [user_temp, windows / "Temp", home / "Downloads"]
    )


@pytest.mark.parametrize("malformed_kind", ["drive", "home", "windows", "program_files"])
def test_cleanup_roots_reject_drives_home_windows_and_program_files_as_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, malformed_kind: str
) -> None:
    home = tmp_path / "home"
    windows = tmp_path / "Windows"
    program_files = tmp_path / "Program Files"
    malformed = {
        "drive": Path(tmp_path.anchor),
        "home": home,
        "windows": windows,
        "program_files": program_files,
    }[malformed_kind]
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("TEMP", str(malformed))
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.setenv("SystemRoot", str(windows))
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.setattr(system_tools, "_chrome_cache_roots", lambda settings: [])

    roots = _cleanup_roots(Settings())

    assert Path(os.path.abspath(str(malformed))) not in roots
    assert roots == _deduplicate_paths([windows / "Temp", home / "Downloads"])


def test_validate_cleanup_target_accepts_only_exact_regular_file_below_root(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nested" / "file.txt"
    target.parent.mkdir()
    target.write_text("temporary", encoding="utf-8")

    validated = _validate_cleanup_target(str(target), [tmp_path])

    assert validated == target.resolve()


@pytest.mark.parametrize(
    ("relative", "message"),
    [
        ("", "Path is empty"),
        ("bad\x00path", "null character"),
        ("../escape.txt", "traversal"),
        ("missing.txt", "File does not exist"),
        ("directory", "Only regular files"),
    ],
)
def test_validate_cleanup_target_rejects_invalid_targets(
    tmp_path: Path, relative: str, message: str
) -> None:
    (tmp_path / "directory").mkdir()
    raw = relative if relative in {"", "bad\x00path", "../escape.txt"} else str(tmp_path / relative)

    with pytest.raises(ValueError, match=message):
        _validate_cleanup_target(raw, [tmp_path])


def test_validate_cleanup_target_rejects_root_and_outside_file(tmp_path: Path) -> None:
    root = tmp_path / "approved"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")

    with pytest.raises(ValueError, match="entire cleanup root"):
        _validate_cleanup_target(str(root), [root])
    with pytest.raises(ValueError, match="outside the allowed"):
        _validate_cleanup_target(str(outside), [root])
    assert outside.read_text(encoding="utf-8") == "keep"


def test_validate_cleanup_target_rejects_reparse_point_before_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "link-like.txt"
    target.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        system_tools,
        "_is_reparse",
        lambda path, metadata=None: path == target,
    )

    with pytest.raises(ValueError, match="reparse points are not allowed"):
        _validate_cleanup_target(str(target), [tmp_path])

    assert target.exists()


def test_cleanup_validation_is_atomic_when_any_requested_path_is_invalid(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "approved"
    root.mkdir()
    valid = root / "valid.tmp"
    valid.write_text("must survive", encoding="utf-8")
    outside = tmp_path / "outside.tmp"
    outside.write_text("must also survive", encoding="utf-8")
    monkeypatch.setattr(system_tools, "_cleanup_roots", lambda settings: [root])

    result = cleanup_files(
        [str(valid), str(outside)], permanent=True, context=make_context()
    )

    assert not result.success
    assert result.data["deleted"] == []
    assert result.data["failed"][0]["path"] == str(outside)
    assert valid.read_text(encoding="utf-8") == "must survive"
    assert outside.read_text(encoding="utf-8") == "must also survive"


def test_permanent_cleanup_deletes_only_validated_temp_file_once(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "delete.tmp"
    target.write_bytes(b"delete me")
    survivor = tmp_path / "survivor.tmp"
    survivor.write_bytes(b"keep me")
    monkeypatch.setattr(system_tools, "_cleanup_roots", lambda settings: [tmp_path])

    result = cleanup_files(
        [str(target), str(target)], permanent=True, context=make_context()
    )

    assert result.success
    assert result.data == {
        "deleted": [{"path": str(target.resolve()), "bytes": 9, "method": "permanent"}],
        "failed": [],
        "permanent": True,
    }
    assert not target.exists()
    assert survivor.read_bytes() == b"keep me"


def test_recycle_cleanup_uses_injected_sender_without_native_recycle_bin(
    tmp_path: Path, make_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "recycle.tmp"
    target.write_bytes(b"recycle")
    sent: list[str] = []
    monkeypatch.setattr(system_tools, "_cleanup_roots", lambda settings: [tmp_path])
    monkeypatch.setitem(
        sys.modules,
        "send2trash",
        SimpleNamespace(send2trash=lambda path: sent.append(path)),
    )

    result = cleanup_files([str(target)], context=make_context())

    assert result.success
    assert sent == [str(target.resolve())]
    assert result.data["deleted"][0]["method"] == "recycle_bin"
    assert target.exists(), "The mocked sender, not the test, owns any simulated removal."


def test_cleanup_requires_explicit_paths(make_context) -> None:
    result = cleanup_files([], permanent=True, context=make_context())

    assert not result.success
    assert result.data == {}
    assert result.error == result.message
    assert "at least one explicit file path" in result.message
