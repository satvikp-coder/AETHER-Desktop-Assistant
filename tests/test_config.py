from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from aether.core.config import Settings, app_data_dir


def test_missing_settings_file_returns_fresh_defaults(tmp_path: Path) -> None:
    first = Settings.load(tmp_path / "missing.json")
    second = Settings.load(tmp_path / "missing.json")

    assert first == Settings()
    assert first.project_folders == {}
    assert first.chrome_profile_aliases == {}
    assert first.project_folders is not second.project_folders


def test_settings_round_trip_preserves_every_field(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "settings.json"
    expected = Settings(
        model_repo="example/模型",
        model_filename="model.gguf",
        model_context=8192,
        model_threads=6,
        max_agent_steps=12,
        chrome_profile_aliases={"work": "Profile 2", "个人": "Default"},
        project_folders={"code": str(tmp_path / "code"), "研究": "C:/research"},
        startup_enabled=True,
        voice_enabled=True,
        wake_word_enabled=True,
        whisper_model="small.en",
        piper_voice="en_GB-alan-low",
        hotkey="<ctrl>+<shift>+a",
        auto_approve_state_changes=True,
        confirm_state_changes=True,
    )

    assert expected.save(path) == path
    loaded = Settings.load(path)

    assert asdict(loaded) == asdict(expected)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["model_repo"] == "example/模型"
    assert not list(path.parent.glob("settings-*.json"))


def test_fresh_defaults_enable_voice_and_super_nim_but_not_cloud_consent() -> None:
    settings = Settings()

    assert settings.voice_enabled is True
    assert settings.wake_word_enabled is True
    assert settings.nim_model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert settings.nim_cloud_consent is False


def test_legacy_config_does_not_enable_microphone_features(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"model_context": 4096}), encoding="utf-8")

    settings = Settings.load(path)

    assert settings.voice_enabled is False
    assert settings.wake_word_enabled is False
    assert settings.nim_cloud_consent is False


def test_utf8_bom_config_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text('\ufeff{"start_in_tray": false, "voice_enabled": true}', encoding="utf-8")

    settings = Settings.load(path)

    assert settings.start_in_tray is False
    assert settings.voice_enabled is True
    assert not path.with_suffix(".invalid.json").exists()


def test_load_ignores_unknown_fields_without_losing_known_values(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"model_context": 2048, "future_option": {"enabled": True}}),
        encoding="utf-8",
    )

    loaded = Settings.load(path)

    assert loaded.model_context == 2048
    assert not hasattr(loaded, "future_option")
    assert path.exists()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"model_context": 511}, "model_context"),
        ({"model_context": 32769}, "model_context"),
        ({"model_threads": 0}, "model_threads"),
        ({"model_threads": 129}, "model_threads"),
        ({"max_agent_steps": 0}, "max_agent_steps"),
        ({"max_agent_steps": 33}, "max_agent_steps"),
        ({"whisper_model": "large-v3"}, "Whisper"),
        ({"project_folders": {" ": str(Path("code"))}}, "Project folder"),
        ({"project_folders": {"code": 42}}, "Project folder"),
    ],
)
def test_validation_rejects_out_of_range_or_malformed_values(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Settings(**overrides).validate()  # type: ignore[arg-type]


@pytest.mark.parametrize("model_context", [512, 32768])
@pytest.mark.parametrize("model_threads", [1, 128])
@pytest.mark.parametrize("max_agent_steps", [1, 32])
def test_validation_accepts_documented_boundaries(
    model_context: int, model_threads: int, max_agent_steps: int
) -> None:
    Settings(
        model_context=model_context,
        model_threads=model_threads,
        max_agent_steps=max_agent_steps,
    ).validate()


def test_invalid_save_does_not_create_a_settings_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    with pytest.raises(ValueError, match="model_context"):
        Settings(model_context=100).save(path)

    assert not path.exists()


@pytest.mark.parametrize(
    "contents",
    [
        "{not valid json",
        "[]",
        '"a string"',
        '{"model_context": 1}',
    ],
)
def test_corrupt_or_invalid_settings_are_preserved_as_invalid_backup(
    tmp_path: Path, contents: str
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match="Could not load settings") as caught:
        Settings.load(path)

    backup = tmp_path / "settings.invalid.json"
    assert not path.exists()
    assert backup.read_text(encoding="utf-8") == contents
    assert isinstance(caught.value.__cause__, (ValueError, TypeError, json.JSONDecodeError))


def test_resolve_project_folder_supports_alias_and_direct_path(tmp_path: Path) -> None:
    aliased = tmp_path / "aliased"
    direct = tmp_path / "direct"
    settings = Settings(project_folders={"code": str(aliased)})

    assert settings.resolve_project_folder("code") == aliased.resolve()
    assert settings.resolve_project_folder(str(direct)) == direct.resolve()


def test_app_data_dir_honors_absolute_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = tmp_path / "aether-data"
    monkeypatch.setenv("AETHER_DATA_DIR", str(override))

    assert app_data_dir() == override.resolve()
