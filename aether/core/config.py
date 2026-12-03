"""Persistent, JSON-backed application configuration."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

APP_NAME = "AETHER"
UI_SCHEMA_VERSION = 1
DEFAULT_NIM_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
SUPPORTED_NIM_MODELS = (
    DEFAULT_NIM_MODEL,
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3-ultra-550b-a55b",
)
_SETTINGS_LOCK = threading.RLock()


def app_data_dir() -> Path:
    """Return the per-user writable model and runtime data directory."""
    override = os.environ.get("AETHER_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / APP_NAME
    return Path.home() / ".aether"


def default_config_path() -> Path:
    """Store portable preferences in Roaming AppData, separate from large models."""
    override = os.environ.get("AETHER_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve() / "config.json"
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / APP_NAME / "config.json"
    return app_data_dir() / "config.json"


@dataclass
class Settings:
    model_repo: str | None = None
    model_filename: str | None = None
    model_context: int = 4096
    model_threads: int = max(1, min(8, os.cpu_count() or 4))
    max_agent_steps: int = 8
    chrome_profile_aliases: dict[str, str] = field(default_factory=dict)
    project_folders: dict[str, str] = field(default_factory=dict)
    startup_enabled: bool = False
    start_in_tray: bool = False
    ui_schema_version: int = UI_SCHEMA_VERSION
    voice_enabled: bool = True
    wake_word_enabled: bool = True
    nim_enabled: bool = True
    nim_model: str = DEFAULT_NIM_MODEL
    nim_timeout_seconds: int = 30
    nim_cloud_consent: bool = False
    whisper_model: str = "base.en"
    piper_voice: str = "en_US-lessac-medium"
    hotkey: str = "<alt>+space"
    auto_approve_state_changes: bool = False
    confirm_state_changes: bool = False

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        config_path = path or default_config_path()
        # Reading, validating, and preserving a broken file are one operation.
        # This prevents concurrent loads/saves in this process from racing the
        # atomic replacement or moving a newly repaired configuration aside.
        with _SETTINGS_LOCK:
            if not config_path.exists():
                return cls()
            try:
                raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("The settings root must be a JSON object.")
                allowed = {item.name for item in fields(cls)}
                values: dict[str, Any] = {
                    key: value for key, value in raw.items() if key in allowed
                }
                # Preserve the pre-voice defaults during migration. Fresh installs
                # enable voice, but an older config must not start the microphone
                # merely because new fields were introduced.
                values.setdefault("voice_enabled", False)
                values.setdefault("wake_word_enabled", False)
                # v1.1.0 started hidden by default, which looked like a failed
                # launch. Migrate once to a visible startup while preserving the
                # explicit preference on later config versions.
                if "ui_schema_version" not in raw:
                    values["start_in_tray"] = False
                else:
                    values.setdefault("start_in_tray", False)
                values.setdefault("ui_schema_version", UI_SCHEMA_VERSION)
                settings = cls(**values)
                settings.validate()
                return settings
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                # Preserve a damaged file instead of silently destroying user settings.
                backup = config_path.with_suffix(".invalid.json")
                try:
                    config_path.replace(backup)
                    detail = f" The invalid file was preserved as {backup}."
                except OSError as backup_error:
                    detail = f" The invalid file could not be moved: {backup_error}."
                raise ValueError(f"Could not load settings from {config_path}: {exc}.{detail}") from exc

    @staticmethod
    def _validate_optional_string(name: str, value: str | None) -> None:
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string or null.")

    @staticmethod
    def _validate_string(name: str, value: str, *, allow_empty: bool = False) -> None:
        if not isinstance(value, str) or (not allow_empty and not value.strip()):
            requirement = "a string" if allow_empty else "a non-empty string"
            raise ValueError(f"{name} must be {requirement}.")

    @staticmethod
    def _validate_integer(name: str, value: int, minimum: int, maximum: int) -> None:
        # bool is an int subclass, but true/false are not valid numeric settings.
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"{name} must be an integer.")
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}.")

    @staticmethod
    def _validate_aliases(name: str, values: dict[str, str]) -> None:
        if not isinstance(values, dict):
            raise ValueError(f"{name} must be a JSON object of string aliases and values.")
        for alias, value in values.items():
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError(f"{name} aliases must be non-empty strings.")
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} values must be non-empty strings.")

    def validate(self) -> None:
        self._validate_optional_string("model_repo", self.model_repo)
        self._validate_optional_string("model_filename", self.model_filename)
        self._validate_integer("model_context", self.model_context, 512, 32768)
        self._validate_integer("model_threads", self.model_threads, 1, 128)
        self._validate_integer("max_agent_steps", self.max_agent_steps, 1, 32)
        self._validate_integer("ui_schema_version", self.ui_schema_version, 1, UI_SCHEMA_VERSION)
        self._validate_aliases("Chrome profile", self.chrome_profile_aliases)
        self._validate_aliases("Project folder", self.project_folders)
        for name in (
            "startup_enabled",
            "start_in_tray",
            "voice_enabled",
            "wake_word_enabled",
            "nim_enabled",
            "nim_cloud_consent",
            "auto_approve_state_changes",
            "confirm_state_changes",
        ):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean.")
        self._validate_string("nim_model", self.nim_model)
        if self.nim_model not in SUPPORTED_NIM_MODELS:
            raise ValueError(f"Unsupported NVIDIA NIM model: {self.nim_model!r}.")
        self._validate_integer("nim_timeout_seconds", self.nim_timeout_seconds, 1, 300)
        self._validate_string("whisper_model", self.whisper_model)
        if self.whisper_model not in {"tiny.en", "base.en", "small.en"}:
            raise ValueError("Unsupported Whisper model.")
        self._validate_string("piper_voice", self.piper_voice)
        self._validate_string("hotkey", self.hotkey)

    def save(self, path: Path | None = None) -> Path:
        with _SETTINGS_LOCK:
            self.validate()
            config_path = path or default_config_path()
            config_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(asdict(self), indent=2, ensure_ascii=False)
            # Atomic replacement prevents a crash from leaving a half-written config.
            handle, temporary = tempfile.mkstemp(
                prefix="settings-", suffix=".json", dir=config_path.parent
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, config_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            return config_path

    def resolve_project_folder(self, name_or_path: str) -> Path:
        candidate = self.project_folders.get(name_or_path, name_or_path)
        return Path(candidate).expanduser().resolve()
