"""Read-only storage analysis and narrowly scoped Windows cleanup tools."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from aether.core.config import Settings
from aether.core.contracts import RiskLevel, ToolContext, ToolResult
from aether.core.hardware import detect_hardware
from aether.core.registry import ToolRegistry, object_schema

_MAX_ERRORS = 20
_MAX_FINDINGS_PER_CATEGORY = 120
_MAX_SCAN_FILES = 8_000
_MAX_SCAN_DIRECTORIES = 8_000
_MAX_SCAN_DEPTH = 10
_LARGE_FILE_BYTES = 100 * 1024 * 1024
_OLD_INSTALLER_SECONDS = 30 * 24 * 60 * 60
_OLD_DOWNLOAD_SECONDS = 90 * 24 * 60 * 60
_TEMP_FILE_MIN_AGE = 24 * 60 * 60
_WINDOWS_TEMP_MIN_AGE = 7 * 24 * 60 * 60
_MAX_HASH_BUDGET = 512 * 1024 * 1024
_MAX_HASH_FILE_BYTES = 256 * 1024 * 1024
_HASH_CHUNK_BYTES = 1024 * 1024
_MAX_HEALTH_PROCESSES = 512
_MAX_HEALTH_DISKS = 64
_HEALTH_CPU_SAMPLE_SECONDS = 0.1
_REPARSE_POINT = 0x400
_INSTALLER_SUFFIXES = {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle"}
_IMPORTANT_FILE_KINDS = {
    "document": {
        ".txt", ".md", ".rtf", ".pdf", ".doc", ".docx", ".odt", ".epub",
        ".xls", ".xlsx", ".xlsm", ".ods", ".csv", ".tsv", ".ppt", ".pptx", ".odp",
    },
    "code": {
        ".py", ".pyw", ".ipynb", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".cc",
        ".cpp", ".cxx", ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift",
        ".kt", ".kts", ".scala", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd",
        ".sql", ".html", ".htm", ".css", ".scss", ".json", ".yaml", ".yml", ".toml",
        ".xml", ".ini", ".cfg", ".r", ".lua", ".pl", ".vbs",
    },
    "archive": {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".tbz2", ".xz", ".txz", ".zst", ".cab"},
    "ISO image": {".iso"},
    "media": {
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".heif", ".svg",
        ".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".wma", ".mp4", ".mkv", ".avi", ".mov",
        ".wmv", ".webm", ".m4v",
    },
}
_IMPORTANT_SUFFIX_TO_KIND = {
    suffix: kind for kind, suffixes in _IMPORTANT_FILE_KINDS.items() for suffix in suffixes
}
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _FileRecord:
    path: Path
    size: int
    modified: float


@dataclass
class _ScanResult:
    root: Path
    files: list[_FileRecord] = field(default_factory=list)
    total_bytes: int = 0
    truncated: bool = False
    accessible: bool = True
    errors: list[str] = field(default_factory=list)


class _Findings:
    """Collect bounded findings while retaining aggregate byte counts."""

    def __init__(self) -> None:
        self.safe: list[dict[str, Any]] = []
        self.review: list[dict[str, Any]] = []
        self.important: list[dict[str, Any]] = []
        self.safe_bytes = 0
        self.review_bytes = 0
        self.important_bytes = 0
        self.safe_count = 0
        self.review_count = 0
        self.important_count = 0
        self.omitted = 0

    def add(self, safe: bool, record: _FileRecord, reason: str, **extra: Any) -> None:
        if safe:
            self.safe_count += 1
            self.safe_bytes += record.size
            destination = self.safe
            category = "Safe to Delete"
        else:
            self.review_count += 1
            self.review_bytes += record.size
            destination = self.review
            category = "Needs Review"
        if len(destination) >= _MAX_FINDINGS_PER_CATEGORY:
            self.omitted += 1
            return
        finding: dict[str, Any] = {
            "path": str(record.path),
            "bytes": record.size,
            "category": category,
            "reason": reason,
        }
        finding.update(extra)
        destination.append(finding)

    def add_important(self, record: _FileRecord, reason: str, **extra: Any) -> None:
        """Add to the non-additive shortlist of valuable/large/old Downloads files."""

        self.important_count += 1
        self.important_bytes += record.size
        if len(self.important) >= _MAX_FINDINGS_PER_CATEGORY:
            self.omitted += 1
            return
        finding: dict[str, Any] = {
            "path": str(record.path),
            "bytes": record.size,
            "category": "Important Review",
            "reason": reason,
        }
        finding.update(extra)
        self.important.append(finding)

    def as_dict(self) -> dict[str, Any]:
        return {
            "safe_to_delete": self.safe,
            "needs_review": self.review,
            "important_review": self.important,
            "summary": {
                "safe_to_delete_files": self.safe_count,
                "safe_to_delete_bytes": self.safe_bytes,
                "needs_review_files": self.review_count,
                "needs_review_bytes": self.review_bytes,
                "important_review_files": self.important_count,
                "important_review_bytes": self.important_bytes,
                "important_review_overlaps_other_categories": True,
                "findings_returned": len(self.safe) + len(self.review) + len(self.important),
                "findings_omitted": self.omitted,
            },
        }


def _error_text(path: Path, exc: BaseException) -> str:
    text = f"{path}: {exc}"
    return text[:500]


def _is_reparse(path: Path, metadata: os.stat_result | None = None) -> bool:
    try:
        info = metadata if metadata is not None else path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _scan_tree(
    root: Path,
    *,
    file_limit: int = _MAX_SCAN_FILES,
    directory_limit: int = _MAX_SCAN_DIRECTORIES,
    depth_limit: int = _MAX_SCAN_DEPTH,
) -> _ScanResult:
    """Walk regular files without following links, with deterministic work caps."""
    result = _ScanResult(root=root)
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        result.accessible = False
        return result
    except OSError as exc:
        result.accessible = False
        result.errors.append(_error_text(root, exc))
        return result
    if not stat.S_ISDIR(root_info.st_mode) or _is_reparse(root, root_info):
        result.accessible = False
        result.errors.append(f"{root}: not a safe, accessible directory")
        return result

    pending: list[tuple[Path, int]] = [(root, 0)]
    visited_directories = 0
    stop = False
    while pending and not stop:
        directory, depth = pending.pop()
        visited_directories += 1
        if visited_directories > directory_limit:
            result.truncated = True
            break
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if _is_reparse(path, info):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            if depth < depth_limit:
                                pending.append((path, depth + 1))
                            else:
                                result.truncated = True
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        if len(result.files) >= file_limit:
                            result.truncated = True
                            stop = True
                            break
                        result.files.append(_FileRecord(path, info.st_size, info.st_mtime))
                        result.total_bytes += info.st_size
                    except (FileNotFoundError, PermissionError, OSError) as exc:
                        if len(result.errors) < _MAX_ERRORS:
                            result.errors.append(_error_text(path, exc))
        except (FileNotFoundError, PermissionError, OSError) as exc:
            if len(result.errors) < _MAX_ERRORS:
                result.errors.append(_error_text(directory, exc))
    return result


def _fixed_drives() -> list[Path]:
    if os.name != "nt":
        return [Path(Path.home().anchor or "/")]
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mask = int(kernel32.GetLogicalDrives())
        drives: list[Path] = []
        for index in range(26):
            if not mask & (1 << index):
                continue
            root = f"{chr(ord('A') + index)}:\\"
            # DRIVE_FIXED == 3; network, removable, RAM, and optical drives are excluded.
            if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == 3:
                drives.append(Path(root))
        return drives
    except (AttributeError, OSError, ValueError):
        system_drive = os.environ.get("SystemDrive", "C:")
        return [Path(system_drive + "\\")]


def _temporary_root() -> Path:
    return Path(os.environ.get("TEMP") or os.environ.get("TMP") or Path.home() / "AppData/Local/Temp")


def _windows_temp_root() -> Path:
    return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp"


def _windows_update_download_root() -> Path:
    return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "SoftwareDistribution" / "Download"


def _deduplicate_paths(paths: Iterable[Path]) -> list[Path]:
    output: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        absolute = Path(os.path.abspath(os.path.expandvars(str(path.expanduser()))))
        key = os.path.normcase(os.path.normpath(str(absolute)))
        if key not in seen:
            seen.add(key)
            output.append(absolute)
    return output


def _chrome_cache_roots(settings: Settings) -> list[Path]:
    profiles: list[Path] = []
    local_data = os.environ.get("LOCALAPPDATA")
    if local_data:
        user_data = Path(local_data) / "Google/Chrome/User Data"
        profiles.append(user_data / "Default")
        try:
            with os.scandir(user_data) as entries:
                profile_names = sorted(
                    entry.name
                    for entry in entries
                    if entry.name.startswith("Profile ") and entry.is_dir(follow_symlinks=False)
                )
                profiles.extend(user_data / name for name in profile_names[:32])
        except OSError:
            _LOGGER.debug("Could not enumerate Chrome profiles for cache analysis.", exc_info=True)
    for configured in settings.chrome_profile_aliases.values():
        profile = Path(configured).expanduser()
        # An alias may point either to User Data or to one profile.
        if profile.name in {"Default", "Guest Profile"} or profile.name.startswith("Profile "):
            profiles.append(profile)
        else:
            profiles.append(profile / "Default")

    cache_names = (
        Path("Cache"),
        Path("Code Cache"),
        Path("GPUCache"),
        Path("Service Worker/CacheStorage"),
        Path("Service Worker/ScriptCache"),
    )
    return _deduplicate_paths(profile / cache for profile in profiles for cache in cache_names)


def _downloads_root() -> Path:
    return Path.home() / "Downloads"


def _recycle_roots() -> list[Path]:
    return [drive / "$Recycle.Bin" for drive in _fixed_drives()]


def _location(path: Path, kind: str) -> dict[str, Any]:
    scan = _scan_tree(path)
    data: dict[str, Any] = {
        "path": str(path),
        "kind": kind,
        "accessible": scan.accessible,
        "bytes": scan.total_bytes,
        "files": len(scan.files),
        "complete": scan.accessible and not scan.truncated and not scan.errors,
        "truncated": scan.truncated,
    }
    if scan.errors:
        data["errors"] = scan.errors[:5]
    return data


def disk_usage(*, context: ToolContext) -> ToolResult:
    """Report fixed-drive capacity and bounded sizes of common disposable storage."""
    drives: list[dict[str, Any]] = []
    errors: list[str] = []
    for drive in _fixed_drives():
        try:
            usage = shutil.disk_usage(drive)
            drives.append(
                {
                    "path": str(drive),
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                }
            )
        except OSError as exc:
            if len(errors) < _MAX_ERRORS:
                errors.append(_error_text(drive, exc))

    locations = [
        _location(_temporary_root(), "user_temp"),
        _location(_windows_temp_root(), "windows_temp"),
        _location(_windows_update_download_root(), "windows_update_download_cache"),
    ]
    locations.extend(_location(path, "chrome_cache") for path in _chrome_cache_roots(context.settings))
    locations.extend(_location(path, "recycle_bin") for path in _recycle_roots())
    return ToolResult(
        success=bool(drives),
        message=f"Reported {len(drives)} fixed drive(s) and {len(locations)} storage location(s).",
        data={"drives": drives, "locations": locations, "errors": errors},
        error=None if drives else "No fixed drives were accessible.",
    )


def _read_recycle_original_path(metadata: Path) -> str | None:
    """Read the original path from a Windows $I recycle-bin metadata file."""
    try:
        with metadata.open("rb") as stream:
            header = stream.read(28)
            if len(header) < 24:
                return None
            version = struct.unpack_from("<Q", header, 0)[0]
            if version == 1:
                remainder = stream.read(520)
                raw = header[24:] + remainder
                return raw.split(b"\x00", 1)[0].decode("mbcs", errors="replace") or None
            if version == 2:
                if len(header) < 28:
                    return None
                characters = struct.unpack_from("<I", header, 24)[0]
                if characters > 32_768:
                    return None
                raw = stream.read(characters * 2)
                return raw.decode("utf-16-le", errors="replace").rstrip("\x00") or None
    except (OSError, struct.error, UnicodeError):
        return None
    return None


def _hash_file(record: _FileRecord) -> str:
    current = record.path.lstat()
    if _is_reparse(record.path, current) or not stat.S_ISREG(current.st_mode) or current.st_size != record.size:
        raise OSError("File changed or became a link before hashing.")
    digest = hashlib.blake2b(digest_size=32)
    with record.path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size != record.size:
            raise OSError("File changed while opening it for hashing.")
        while True:
            chunk = stream.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _duplicate_records(
    files: list[_FileRecord], errors: list[str]
) -> tuple[dict[str, tuple[Path, str]], bool]:
    """Return duplicate path -> (kept path, digest), and whether work was capped."""
    groups: dict[int, list[_FileRecord]] = defaultdict(list)
    for record in files:
        if record.size > 0:
            groups[record.size].append(record)
    duplicates: dict[str, tuple[Path, str]] = {}
    remaining_budget = _MAX_HASH_BUDGET
    capped = False
    candidate_groups = sorted(
        (group for group in groups.values() if 1 < len(group) <= 20),
        key=lambda group: (-group[0].size, str(group[0].path)),
    )
    for group in candidate_groups:
        size = group[0].size
        required = size * len(group)
        if size > _MAX_HASH_FILE_BYTES or required > remaining_budget:
            capped = True
            continue
        remaining_budget -= required
        by_digest: dict[str, list[_FileRecord]] = defaultdict(list)
        for record in sorted(group, key=lambda item: str(item.path)):
            try:
                by_digest[_hash_file(record)].append(record)
            except OSError as exc:
                if len(errors) < _MAX_ERRORS:
                    errors.append(_error_text(record.path, exc))
        for digest, matches in by_digest.items():
            if len(matches) < 2:
                continue
            ordered = sorted(matches, key=lambda item: (item.modified, str(item.path)))
            kept = ordered[0].path
            for record in ordered[1:]:
                duplicates[os.path.normcase(str(record.path))] = (kept, digest)
    return duplicates, capped


def analyze_cleanup(*, context: ToolContext) -> ToolResult:
    """Analyze cleanup candidates without changing any files."""
    started = time.monotonic()
    now = time.time()
    findings = _Findings()
    errors: list[str] = []
    truncated = False
    seen: set[str] = set()
    scanned_files = 0
    scanned_bytes = 0

    roots: list[tuple[Path, str, float]] = [
        (_temporary_root(), "Temporary file older than 24 hours.", _TEMP_FILE_MIN_AGE),
        (_windows_temp_root(), "Windows temporary file older than 7 days; administrator rights may be required.", _WINDOWS_TEMP_MIN_AGE),
        (
            _windows_update_download_root(),
            "Windows Update download cache file; cleanup can require administrator rights and files currently in use must be left alone.",
            0.0,
        ),
    ]
    roots.extend(
        (path, "Chrome profile cache file; close Chrome before cleanup.", 0.0)
        for path in _chrome_cache_roots(context.settings)
    )
    for root, reason, minimum_age in roots:
        scan = _scan_tree(root)
        scanned_files += len(scan.files)
        scanned_bytes += scan.total_bytes
        truncated = truncated or scan.truncated
        for error in scan.errors:
            if len(errors) < _MAX_ERRORS:
                errors.append(error)
        for record in scan.files:
            key = os.path.normcase(str(record.path))
            if key in seen or now - record.modified < minimum_age:
                continue
            seen.add(key)
            findings.add(True, record, reason)

    for recycle_root in _recycle_roots():
        scan = _scan_tree(recycle_root)
        scanned_files += len(scan.files)
        scanned_bytes += scan.total_bytes
        truncated = truncated or scan.truncated
        for error in scan.errors:
            if len(errors) < _MAX_ERRORS:
                errors.append(error)
        for record in scan.files:
            if not record.path.name.startswith("$R"):
                continue
            key = os.path.normcase(str(record.path))
            if key in seen:
                continue
            seen.add(key)
            metadata_path = record.path.with_name("$I" + record.path.name[2:])
            original = _read_recycle_original_path(metadata_path)
            reason = "File already in the Recycle Bin; use empty_recycle_bin to remove it permanently."
            recycle_extra: dict[str, Any] = {}
            if original:
                recycle_extra["original_path"] = original
            findings.add(True, record, reason, **recycle_extra)

    downloads = _downloads_root()
    download_scan = _scan_tree(downloads)
    scanned_files += len(download_scan.files)
    scanned_bytes += download_scan.total_bytes
    truncated = truncated or download_scan.truncated
    for error in download_scan.errors:
        if len(errors) < _MAX_ERRORS:
            errors.append(error)
    duplicates, hash_capped = _duplicate_records(download_scan.files, errors)
    truncated = truncated or hash_capped
    for record in download_scan.files:
        key = os.path.normcase(str(record.path))
        reasons: list[str] = []
        extra: dict[str, Any] = {}
        duplicate = duplicates.get(key)
        if duplicate:
            kept, digest = duplicate
            reasons.append(f"Confirmed duplicate of {kept} (BLAKE2-256).")
            extra["duplicate_of"] = str(kept)
            extra["blake2_256"] = digest
        if record.size >= _LARGE_FILE_BYTES:
            reasons.append("Large Downloads file (at least 100 MiB); confirm it is no longer needed.")
        if record.path.suffix.lower() in _INSTALLER_SUFFIXES and now - record.modified >= _OLD_INSTALLER_SECONDS:
            reasons.append("Installer in Downloads is at least 30 days old; installed software does not normally need it.")
        if reasons:
            findings.add(False, record, " ".join(reasons), **extra)

        important_reasons: list[str] = []
        important_extra: dict[str, Any] = {}
        kind = _IMPORTANT_SUFFIX_TO_KIND.get(record.path.suffix.lower())
        if kind:
            important_reasons.append(f"{kind.capitalize()} file in Downloads; review its contents before considering deletion.")
            important_extra["file_kind"] = kind
        age_seconds = now - record.modified
        if age_seconds >= _OLD_DOWNLOAD_SECONDS:
            important_reasons.append("Downloads file is at least 90 days old; confirm it is no longer needed.")
            important_extra["age_days"] = int(age_seconds // (24 * 60 * 60))
        if record.size >= _LARGE_FILE_BYTES:
            important_reasons.append("Large Downloads file (at least 100 MiB); confirm it is no longer needed.")
        if important_reasons:
            findings.add_important(record, " ".join(important_reasons), **important_extra)

    result = findings.as_dict()
    result["summary"].update(
        {
            "scanned_files": scanned_files,
            "scanned_bytes": scanned_bytes,
            "truncated": truncated,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "analysis_only": True,
        }
    )
    result["errors"] = errors[:_MAX_ERRORS]
    result["generated_at"] = datetime.now(UTC).isoformat()
    return ToolResult(
        success=True,
        message="Cleanup analysis completed; no files were deleted.",
        data=result,
    )


def _cleanup_roots(settings: Settings) -> list[Path]:
    candidates = _deduplicate_paths(
        [_temporary_root(), _windows_temp_root(), _downloads_root(), *_chrome_cache_roots(settings)]
    )
    windows = Path(os.path.abspath(os.environ.get("SystemRoot", r"C:\Windows")))
    windows_temp = Path(os.path.abspath(str(_windows_temp_root())))
    protected = [windows]
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        if os.environ.get(variable):
            protected.append(Path(os.path.abspath(os.environ[variable])))
    roots: list[Path] = []
    home = Path(os.path.abspath(str(Path.home())))
    for root in candidates:
        # Never turn a malformed TEMP setting into permission to clean a drive,
        # profile, Windows, or Program Files tree. Windows\Temp is the sole exception.
        if root.parent == root or os.path.normcase(str(root)) == os.path.normcase(str(home)):
            continue
        if any(_is_within(root, item) for item in protected) and not _is_within(root, windows_temp):
            continue
        roots.append(root)
    return roots


def _is_within(path: Path, root: Path) -> bool:
    try:
        return os.path.normcase(os.path.commonpath([str(path), str(root)])) == os.path.normcase(str(root))
    except (ValueError, OSError):
        return False


def _validate_cleanup_target(raw_path: str, roots: list[Path]) -> Path:
    if not raw_path or "\x00" in raw_path:
        raise ValueError("Path is empty or contains a null character.")
    expanded = Path(os.path.expandvars(raw_path)).expanduser()
    if ".." in expanded.parts:
        raise ValueError("Parent-directory traversal is not allowed.")
    candidate = Path(os.path.abspath(str(expanded)))
    if not candidate.is_absolute():
        raise ValueError("An absolute path is required.")
    root = next((item for item in roots if _is_within(candidate, item)), None)
    if root is None:
        raise ValueError("Path is outside the allowed temporary, Chrome cache, and Downloads roots.")
    if os.path.normcase(str(candidate)) == os.path.normcase(str(root)):
        raise ValueError("Deleting an entire cleanup root is not allowed.")

    # Check every existing component below the approved root, including the target.
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path is outside the selected cleanup root.") from exc
    current = root
    for component in relative.parts:
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError as exc:
            raise ValueError("File does not exist.") from exc
        except OSError as exc:
            raise ValueError(f"Cannot inspect path safely: {exc}") from exc
        if _is_reparse(current, info):
            raise ValueError("Symbolic links, junctions, and other reparse points are not allowed.")

    try:
        resolved_root = root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Cannot resolve path safely: {exc}") from exc
    if not _is_within(resolved, resolved_root) or resolved == resolved_root:
        raise ValueError("Resolved path escapes the selected cleanup root.")
    try:
        info = resolved.lstat()
    except OSError as exc:
        raise ValueError(f"Cannot inspect target: {exc}") from exc
    if _is_reparse(resolved, info) or not stat.S_ISREG(info.st_mode):
        raise ValueError("Only regular files can be deleted.")
    return resolved


def cleanup_files(
    paths: list[str],
    permanent: bool = False,
    *,
    context: ToolContext,
) -> ToolResult:
    """Delete only explicitly named regular files inside approved cleanup roots."""
    roots = _cleanup_roots(context.settings)
    if not paths:
        return ToolResult.failure("Cleanup requires at least one explicit file path; no files were deleted.")
    validated: list[tuple[str, Path]] = []
    seen: set[str] = set()
    try:
        for raw_path in paths:
            target = _validate_cleanup_target(raw_path, roots)
            key = os.path.normcase(str(target))
            if key not in seen:
                seen.add(key)
                validated.append((raw_path, target))
    except ValueError as exc:
        return ToolResult.failure(
            f"Cleanup rejected; no files were deleted: {exc}",
            error=str(exc),
            deleted=[],
            failed=[{"path": raw_path, "error": str(exc)}],
        )

    deleted: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    sender: Any = None
    if not permanent:
        try:
            from send2trash import send2trash

            sender = send2trash
        except ImportError as exc:
            return ToolResult.failure(
                "send2trash is required unless permanent=True; no files were deleted.",
                error=str(exc),
                deleted=[],
                failed=[{"path": raw, "error": "send2trash is unavailable"} for raw, _ in validated],
            )

    for raw_path, expected in validated:
        try:
            # Revalidate immediately before mutation to reduce check/use races.
            target = _validate_cleanup_target(raw_path, roots)
            if os.path.normcase(str(target)) != os.path.normcase(str(expected)):
                raise OSError("Target changed after validation.")
            size = target.stat().st_size
            if permanent:
                target.unlink()
                method = "permanent"
            else:
                sender(str(target))
                method = "recycle_bin"
            deleted.append({"path": str(target), "bytes": size, "method": method})
        except (OSError, ValueError) as exc:
            failed.append({"path": str(expected), "error": str(exc)[:500]})

    success = not failed
    message = (
        f"Processed {len(deleted)} file(s) using {'permanent deletion' if permanent else 'the Recycle Bin'}."
        if success
        else f"Deleted {len(deleted)} file(s); {len(failed)} failed."
    )
    return ToolResult(
        success=success,
        message=message,
        data={"deleted": deleted, "failed": failed, "permanent": permanent},
        error=None if success else "One or more files could not be deleted.",
    )


def empty_recycle_bin(*, context: ToolContext) -> ToolResult:
    """Empty every accessible fixed-drive Recycle Bin through the Windows shell API."""
    del context
    if sys.platform != "win32":
        return ToolResult.failure("Emptying the Recycle Bin is supported only on Windows.")
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        function = shell32.SHEmptyRecycleBinW
        function.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint]
        function.restype = ctypes.c_long
        # SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
        hresult = int(function(None, None, 0x0001 | 0x0002 | 0x0004))
        if hresult != 0:
            unsigned = hresult & 0xFFFFFFFF
            return ToolResult.failure(
                f"Windows could not empty the Recycle Bin (HRESULT 0x{unsigned:08X}).",
                error=f"HRESULT 0x{unsigned:08X}",
                hresult=unsigned,
            )
        return ToolResult(success=True, message="The Recycle Bin was emptied.", data={"hresult": 0})
    except (AttributeError, OSError) as exc:
        return ToolResult.failure("Windows Recycle Bin API call failed.", error=str(exc))


def run_disk_cleanup(sagerun: bool = False, *, context: ToolContext) -> ToolResult:
    """Launch cleanmgr interactively or with its previously configured sagerun set 1."""
    del context
    if sys.platform != "win32":
        return ToolResult.failure("Disk Cleanup is available only on Windows.")
    executable = shutil.which("cleanmgr.exe") or str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/cleanmgr.exe")
    arguments = [executable]
    if sagerun:
        arguments.append("/sagerun:1")
    try:
        process = subprocess.Popen(
            arguments,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        return ToolResult.failure("Could not launch Windows Disk Cleanup.", error=str(exc), sagerun=sagerun)
    message = (
        "Windows Disk Cleanup was launched with /sagerun:1; it uses the settings previously saved with /sageset:1 and may delete selected files."
        if sagerun
        else "Windows Disk Cleanup was launched. Review its options in the opened window."
    )
    return ToolResult(
        success=True,
        message=message,
        data={"pid": process.pid, "executable": executable, "arguments": arguments, "sagerun": sagerun},
    )


def _health_error(errors: list[str], component: str, exc: BaseException) -> None:
    if len(errors) < _MAX_ERRORS:
        errors.append(f"{component}: {type(exc).__name__}: {exc}"[:500])


def _finite_metric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _is_fixed_partition(partition: Any) -> bool:
    options = {
        option.strip().lower()
        for option in str(getattr(partition, "opts", "") or "").split(",")
        if option.strip()
    }
    if options.intersection({"removable", "cdrom", "network"}):
        return False
    # Windows psutil labels local fixed volumes explicitly. Empty mocked/legacy
    # options are retained; non-empty options without "fixed" are not assumed fixed.
    return os.name != "nt" or not options or "fixed" in options


def _health_disks(errors: list[str]) -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    try:
        partitions = psutil.disk_partitions(all=False)
        for index, partition in enumerate(partitions):
            if index >= _MAX_HEALTH_DISKS:
                break
            if not _is_fixed_partition(partition):
                continue
            mountpoint = str(partition.mountpoint)
            try:
                usage = psutil.disk_usage(mountpoint)
                disks.append(
                    {
                        "device": str(getattr(partition, "device", mountpoint)),
                        "mountpoint": mountpoint,
                        "filesystem": str(getattr(partition, "fstype", "") or ""),
                        "total_bytes": int(usage.total),
                        "used_bytes": int(usage.used),
                        "free_bytes": int(usage.free),
                        "percent": _finite_metric(getattr(usage, "percent", None)),
                    }
                )
            except (psutil.Error, OSError, TypeError, ValueError) as exc:
                _health_error(errors, f"disk {mountpoint}", exc)
    except (psutil.Error, OSError, TypeError, ValueError) as exc:
        _health_error(errors, "disk enumeration", exc)
    return sorted(disks, key=lambda disk: (disk["mountpoint"], disk["device"]))


def _health_processes(errors: list[str]) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    skipped = 0
    truncated = False
    attributes = ["pid", "name", "cpu_percent", "memory_info"]
    try:
        iterator = iter(psutil.process_iter(attrs=attributes, ad_value=None))
    except (psutil.Error, OSError, TypeError, ValueError) as exc:
        _health_error(errors, "process enumeration", exc)
        return {"by_cpu": [], "by_rss": [], "scanned": 0, "skipped": 0, "truncated": False}

    attempts = 0
    while attempts <= _MAX_HEALTH_PROCESSES:
        try:
            process = next(iterator)
        except StopIteration:
            break
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            skipped += 1
            attempts += 1
            continue
        except (psutil.Error, OSError, RuntimeError) as exc:
            _health_error(errors, "process enumeration", exc)
            break
        attempts += 1
        if attempts > _MAX_HEALTH_PROCESSES:
            truncated = True
            break
        try:
            info = process.info
            if not isinstance(info, dict):
                raise TypeError("process information is unavailable")
            raw_pid = info.get("pid")
            if not isinstance(raw_pid, (int, str)) or isinstance(raw_pid, bool):
                raise TypeError("process ID is unavailable")
            pid = int(raw_pid)
            if pid < 0:
                raise ValueError("invalid process ID")
            memory_info = info.get("memory_info")
            raw_rss = getattr(memory_info, "rss", None) if memory_info is not None else None
            if isinstance(memory_info, dict):
                raw_rss = memory_info.get("rss")
            rss = int(raw_rss) if isinstance(raw_rss, (int, float)) and not isinstance(raw_rss, bool) else None
            if rss is not None and rss < 0:
                rss = None
            records.append(
                {
                    "pid": pid,
                    "name": str(info.get("name") or ""),
                    "cpu_percent": _finite_metric(info.get("cpu_percent")),
                    "rss_bytes": rss,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, PermissionError):
            skipped += 1
        except (psutil.Error, OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
            skipped += 1
            _health_error(errors, "process information", exc)

    def top(metric: str) -> list[dict[str, Any]]:
        candidates = [record for record in records if record[metric] is not None]
        ordered = sorted(candidates, key=lambda record: (-record[metric], record["pid"], record["name"]))
        return [dict(record) for record in ordered[:10]]

    return {
        "by_cpu": top("cpu_percent"),
        "by_rss": top("rss_bytes"),
        "scanned": len(records),
        "skipped": skipped,
        "truncated": truncated,
    }


def get_system_health(*, context: ToolContext) -> ToolResult:
    """Return a bounded, best-effort snapshot of local hardware and process health."""
    del context
    errors: list[str] = []
    cpu: dict[str, Any] = {"percent": None, "logical_cores": 0}
    try:
        cpu["percent"] = _finite_metric(psutil.cpu_percent(interval=_HEALTH_CPU_SAMPLE_SECONDS))
    except (psutil.Error, OSError, RuntimeError) as exc:
        _health_error(errors, "CPU usage", exc)
    try:
        cpu["logical_cores"] = max(0, int(psutil.cpu_count(logical=True) or 0))
    except (psutil.Error, OSError, TypeError, ValueError, RuntimeError) as exc:
        _health_error(errors, "CPU count", exc)

    memory: dict[str, Any] = {
        "total_bytes": None,
        "available_bytes": None,
        "used_bytes": None,
        "percent": None,
    }
    try:
        snapshot = psutil.virtual_memory()
        memory.update(
            {
                "total_bytes": int(snapshot.total),
                "available_bytes": int(snapshot.available),
                "used_bytes": int(snapshot.used),
                "percent": _finite_metric(getattr(snapshot, "percent", None)),
            }
        )
    except (psutil.Error, OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        _health_error(errors, "virtual memory", exc)

    battery: dict[str, Any] | None = None
    sensors_battery = getattr(psutil, "sensors_battery", None)
    if sensors_battery is not None:
        try:
            snapshot = sensors_battery()
            if snapshot is not None:
                seconds = int(snapshot.secsleft)
                battery = {
                    "percent": _finite_metric(getattr(snapshot, "percent", None)),
                    "seconds_remaining": seconds if seconds >= 0 else None,
                    "power_plugged": (
                        bool(snapshot.power_plugged) if getattr(snapshot, "power_plugged", None) is not None else None
                    ),
                }
        except (psutil.Error, OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
            _health_error(errors, "battery", exc)

    gpu: dict[str, Any] = {"available": False, "name": None, "vram_gb": None, "backend": None}
    try:
        hardware = detect_hardware()
        gpu.update(
            {
                "available": bool(hardware.has_gpu),
                "name": hardware.gpu_name,
                "vram_gb": hardware.gpu_vram_gb,
                "backend": hardware.gpu_backend,
            }
        )
    except Exception as exc:
        # GPU backends and native drivers are optional and must not hide CPU,
        # memory, disk, battery, or process information.
        gpu["error"] = f"{type(exc).__name__}: {exc}"[:500]
        _health_error(errors, "GPU detection", exc)

    processes = _health_processes(errors)
    disks = _health_disks(errors)
    data = {
        "generated_at": datetime.now(UTC).isoformat(),
        "cpu": cpu,
        "memory": memory,
        "disks": disks,
        "battery": battery,
        "gpu": gpu,
        "processes": processes,
        "errors": errors[:_MAX_ERRORS],
    }
    return ToolResult(
        success=True,
        message=(
            f"System health snapshot captured with {len(disks)} fixed disk(s), "
            f"{processes['scanned']} process(es) inspected, and {len(errors[:_MAX_ERRORS])} warning(s)."
        ),
        data=data,
    )


def register_tools(registry: ToolRegistry) -> None:
    """Register storage analysis and explicit, approval-gated cleanup operations."""
    registry.register(
        "get_system_health",
        "Read a bounded snapshot of CPU, memory, fixed disks, battery, optional GPU, and top processes by CPU and RSS.",
        object_schema(),
        get_system_health,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "disk_usage",
        "Read fixed-drive free space and bounded size estimates for temporary files, Windows Update download cache, Chrome caches, and Recycle Bins.",
        object_schema(),
        disk_usage,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "analyze_cleanup",
        "Read-only bounded scan of temp files, Windows Update download cache, Chrome caches, Recycle Bin contents, Downloads duplicates/large/old files, and an important_review shortlist for documents, code, archives, ISO images, and media. Never deletes files.",
        object_schema(),
        analyze_cleanup,
        RiskLevel.READ_ONLY,
    )
    registry.register(
        "cleanup_files",
        "Delete only explicitly supplied regular files inside temp, Chrome cache, or Downloads roots. Uses the Recycle Bin by default; permanent deletion requires permanent=true.",
        object_schema(
            {
                "paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 32767},
                    "minItems": 1,
                    "maxItems": 100,
                    "uniqueItems": True,
                },
                "permanent": {"type": "boolean", "default": False},
            },
            required=("paths",),
        ),
        cleanup_files,
        RiskLevel.DESTRUCTIVE,
    )
    registry.register(
        "empty_recycle_bin",
        "Permanently empty the Windows Recycle Bin using SHEmptyRecycleBinW.",
        object_schema(),
        empty_recycle_bin,
        RiskLevel.DESTRUCTIVE,
    )
    registry.register(
        "run_disk_cleanup",
        "Launch Microsoft cleanmgr.exe interactively, or with sagerun=true pass /sagerun:1 to use previously saved cleanup settings (which may delete files).",
        object_schema({"sagerun": {"type": "boolean", "default": False, "description": "Pass /sagerun:1 instead of opening only the interactive options UI."}}),
        run_disk_cleanup,
        RiskLevel.DESTRUCTIVE,
    )
