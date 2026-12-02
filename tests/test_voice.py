from __future__ import annotations

import hashlib
from pathlib import Path

from aether.core.config import Settings
from aether.core.voice import VoicePipeline


def test_shutdown_rejects_late_transcribed_commands() -> None:
    delivered: list[str] = []
    pipeline = VoicePipeline(Settings(), delivered.append, lambda event, message: None)
    pipeline._shutdown.set()

    assert pipeline._deliver_text("late command") is False
    assert delivered == []
    pipeline.shutdown()


def test_transcription_rechecks_shutdown_before_delivery() -> None:
    import numpy as np

    delivered: list[str] = []
    pipeline = VoicePipeline(Settings(), delivered.append, lambda event, message: None)

    def finish_after_shutdown(audio) -> str:
        pipeline._shutdown.set()
        return "late command"

    pipeline._transcribe_audio = finish_after_shutdown  # type: ignore[method-assign]
    pipeline._transcribe_chunks([np.zeros(160, dtype=np.float32)])

    assert delivered == []
    pipeline.shutdown()


def test_kokoro_cache_validation_checks_size_and_sha256(tmp_path: Path) -> None:
    path = tmp_path / "voice.bin"
    contents = b"verified voice data"
    path.write_bytes(contents)
    digest = hashlib.sha256(contents).hexdigest()

    assert VoicePipeline._kokoro_cache_valid(path, len(contents), digest)
    assert not VoicePipeline._kokoro_cache_valid(path, len(contents) + 1, digest)
    assert not VoicePipeline._kokoro_cache_valid(path, len(contents), "0" * 64)
