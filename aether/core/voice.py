"""Offline push-to-talk, wake-word, speech recognition, and layered TTS playback."""

from __future__ import annotations

import hashlib
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aether.core.config import Settings, app_data_dir

_SAMPLE_RATE = 16_000
_WAKE_WORD = re.compile(r"\bhey\b[\s,.!?;:\-]*\baether\b", re.IGNORECASE)
_KOKORO_RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
_KOKORO_ARTIFACTS = (
    (
        "kokoro-v1.0.onnx",
        f"{_KOKORO_RELEASE}/kokoro-v1.0.onnx",
        325_505_369,
        "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
    ),
    (
        "voices-v1.0.bin",
        f"{_KOKORO_RELEASE}/voices-v1.0.bin",
        28_214_398,
        "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    ),
)
_KOKORO_DOWNLOAD_LOCK = threading.Lock()
_VOICE_NAME = re.compile(
    r"^(?P<locale>[a-z]{2,3}(?:_[A-Z]{2})?)-(?P<speaker>[A-Za-z0-9-]+)-(?P<quality>[a-z]+)$"
)


class VoicePipeline:
    """A lazy, daemon-threaded offline voice runtime.

    ``on_text`` receives only non-empty transcriptions. ``on_status`` receives
    ``(event, message)`` pairs suitable for the shared UI event contract.
    Nothing that loads an audio or ML library happens during construction.
    """

    def __init__(
        self,
        settings: Settings,
        on_text: Callable[[str], None],
        on_status: Callable[[str, str], None],
    ) -> None:
        self.settings = settings
        self._on_text = on_text
        self._on_status = on_status

        self._state_lock = threading.RLock()
        self._shutdown = threading.Event()
        self._recording = False
        self._recording_stream: Any | None = None
        self._audio_chunks: list[Any] = []

        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()

        self._whisper: Any | None = None
        self._whisper_name: str | None = None
        self._whisper_lock = threading.RLock()

        self._wake_thread: threading.Thread | None = None
        self._wake_stop = threading.Event()
        self._wake_requested = False

        self._kokoro: Any | None = None
        self._kokoro_lock = threading.RLock()
        self._piper: Any | None = None
        self._piper_name: str | None = None
        self._piper_lock = threading.RLock()
        self._speech_queue: queue.Queue[str | None] = queue.Queue()
        self._tts_thread: threading.Thread | None = None

    def _status(self, event: str, message: str) -> None:
        try:
            self._on_status(event, message)
        except Exception:
            # A UI callback must never terminate an audio worker.
            return

    def _spawn(self, name: str, target: Callable[[], None]) -> threading.Thread:
        def run() -> None:
            try:
                target()
            finally:
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        thread = threading.Thread(target=run, name=name, daemon=True)
        with self._workers_lock:
            self._workers.add(thread)
        thread.start()
        return thread

    def _deliver_text(self, text: str) -> bool:
        if self._shutdown.is_set():
            return False
        cleaned = " ".join(text.split()).strip()
        if not cleaned:
            self._status("listening", "No speech detected.")
            return False
        try:
            self._on_text(cleaned)
        except Exception as exc:
            self._status("error", f"Could not deliver transcribed text: {exc}")
            return False
        return True

    def _get_whisper(self) -> Any:
        name = self.settings.whisper_model
        if name not in {"tiny.en", "base.en", "small.en"}:
            raise ValueError("AETHER voice supports 'tiny.en', 'base.en', or 'small.en'.")
        with self._whisper_lock:
            if self._whisper is not None and self._whisper_name == name:
                return self._whisper
            try:
                from faster_whisper import WhisperModel
            except (ImportError, OSError) as exc:
                raise RuntimeError(
                    "Speech recognition requires the optional 'faster-whisper' package."
                ) from exc
            download_root = app_data_dir() / "models" / "whisper"
            download_root.mkdir(parents=True, exist_ok=True)
            try:
                self._whisper = WhisperModel(
                    name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=max(1, self.settings.model_threads),
                    download_root=str(download_root),
                )
                self._whisper_name = name
            except Exception as exc:
                raise RuntimeError(f"Could not load the {name} Whisper model: {exc}") from exc
            return self._whisper

    def _transcribe_audio(self, audio: Any) -> str:
        """Transcribe a mono float32 numpy array and normalize its text."""
        model = self._get_whisper()
        with self._whisper_lock:
            segments, _ = model.transcribe(
                audio,
                language="en",
                beam_size=1,
                vad_filter=True,
                condition_on_previous_text=False,
            )
            text = " ".join(segment.text.strip() for segment in segments if segment.text.strip())
        return " ".join(text.split()).strip()

    def _audio_callback(
        self, indata: Any, frames: int, time_info: Any, status: Any
    ) -> None:
        del frames, time_info
        if self._shutdown.is_set():
            return
        with self._state_lock:
            if self._recording:
                self._audio_chunks.append(indata.copy())
        if status:
            self._status("audio", f"Microphone status: {status}")

    def _start_recording(self) -> bool:
        if self._shutdown.is_set():
            return False
        try:
            import sounddevice as sd
        except (ImportError, OSError) as exc:
            self._status(
                "error", f"Microphone recording requires the 'sounddevice' package: {exc}"
            )
            return False

        self._pause_wake_listener()
        with self._state_lock:
            if self._recording:
                return True
            self._audio_chunks = []
            try:
                stream = sd.InputStream(
                    samplerate=_SAMPLE_RATE,
                    channels=1,
                    dtype="float32",
                    callback=self._audio_callback,
                )
                self._recording_stream = stream
                self._recording = True
                stream.start()
            except Exception as exc:
                self._recording = False
                self._recording_stream = None
                self._status("error", f"Could not open the microphone: {exc}")
                return False
        self._status("listening", "Listening… toggle push-to-talk again to finish.")
        return True

    def _stop_recording(self, transcribe: bool = True) -> bool:
        with self._state_lock:
            if not self._recording:
                return False
            stream = self._recording_stream
            chunks = self._audio_chunks
            self._recording = False
            self._recording_stream = None
            self._audio_chunks = []
        if stream is not None:
            try:
                stream.stop()
            except Exception as exc:
                self._status("audio", f"Could not stop the microphone cleanly: {exc}")
            finally:
                try:
                    stream.close()
                except Exception as exc:
                    self._status("audio", f"Could not close the microphone: {exc}")

        if transcribe and not self._shutdown.is_set():
            self._status("transcribing", "Transcribing…")
            self._spawn("aether-transcription", lambda: self._transcribe_chunks(chunks))
        return True

    def _transcribe_chunks(self, chunks: list[Any]) -> None:
        try:
            if not chunks:
                self._status("listening", "No speech detected.")
                return
            try:
                import numpy as np
            except ImportError as exc:
                raise RuntimeError("Audio transcription requires the 'numpy' package.") from exc
            audio = np.concatenate(chunks, axis=0).reshape(-1).astype(np.float32, copy=False)
            if audio.size == 0:
                self._status("listening", "No speech detected.")
                return
            text = self._transcribe_audio(audio)
            if not self._shutdown.is_set():
                self._deliver_text(text)
        except Exception as exc:
            self._status("error", f"Speech recognition failed: {exc}")
        finally:
            if (
                self._wake_requested
                and not self._shutdown.is_set()
                and not self._recording
            ):
                self.start_wake_listener()

    def toggle_listening(self) -> bool:
        """Toggle push-to-talk; return True while recording, False otherwise."""
        if self._recording:
            self._stop_recording()
            return False
        if not self.settings.voice_enabled:
            self._status("voice", "Voice is disabled in settings.")
            return False
        if self._shutdown.is_set():
            self._status("voice", "The voice pipeline has been shut down.")
            return False
        return self._start_recording()

    def start_wake_listener(self) -> None:
        """Start continuous local 'hey aether' detection when enabled."""
        if not self.settings.voice_enabled or not self.settings.wake_word_enabled:
            self._status("wake", "The wake-word listener is disabled in settings.")
            return
        if self._shutdown.is_set():
            return
        if self._recording:
            self._wake_requested = True
            return
        current = self._wake_thread
        if current is not None and current.is_alive():
            self._wake_requested = True
            return
        self._wake_requested = True
        self._wake_stop.clear()
        self._wake_thread = self._spawn("aether-wake-listener", self._wake_loop)
        self._status("wake", "Listening for ‘hey aether’.")

    def _pause_wake_listener(self) -> None:
        self._wake_stop.set()
        thread = self._wake_thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=3.0)

    def stop_wake_listener(self) -> None:
        self._wake_requested = False
        self._pause_wake_listener()
        self._status("wake", "Wake-word listener stopped.")

    def _wake_loop(self) -> None:
        audio_queue: queue.Queue[Any] = queue.Queue()

        def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
            del frames, time_info
            if not self._wake_stop.is_set() and not self._shutdown.is_set():
                audio_queue.put(indata.copy())
            if status:
                self._status("audio", f"Microphone status: {status}")

        try:
            import numpy as np
            import sounddevice as sd
        except (ImportError, OSError) as exc:
            self._status("error", f"Wake-word listening requires sounddevice and numpy: {exc}")
            return

        window: list[Any] = []
        window_samples = 0
        next_check = time.monotonic() + 1.0
        try:
            with sd.InputStream(
                samplerate=_SAMPLE_RATE,
                channels=1,
                dtype="float32",
                callback=callback,
            ):
                while not self._wake_stop.is_set() and not self._shutdown.is_set():
                    try:
                        chunk = audio_queue.get(timeout=0.15)
                    except queue.Empty:
                        continue
                    window.append(chunk)
                    window_samples += int(chunk.shape[0])
                    # Keep a bounded rolling window of approximately 3 seconds.
                    while window and window_samples - int(window[0].shape[0]) > 3 * _SAMPLE_RATE:
                        window_samples -= int(window.pop(0).shape[0])
                    now = time.monotonic()
                    if window_samples < 2 * _SAMPLE_RATE or now < next_check:
                        continue
                    next_check = now + 1.25
                    audio = np.concatenate(window, axis=0).reshape(-1).astype(
                        np.float32, copy=False
                    )
                    text = self._transcribe_audio(audio)
                    match = _WAKE_WORD.search(text)
                    if match is None:
                        continue

                    command = text[match.end() :].strip(" \t,.!?;:-")
                    if command:
                        self._deliver_text(command)
                    else:
                        self._status("wake", "Wake word detected. Listening for a command…")
                        self._capture_wake_command(audio_queue)
                    window.clear()
                    window_samples = 0
                    while not audio_queue.empty():
                        try:
                            audio_queue.get_nowait()
                        except queue.Empty:
                            break
                    next_check = time.monotonic() + 1.5
        except Exception as exc:
            if not self._wake_stop.is_set() and not self._shutdown.is_set():
                self._status("error", f"Wake-word listener failed: {exc}")

    def _capture_wake_command(self, audio_queue: queue.Queue[Any]) -> None:
        """Capture a post-wake command until silence, without another hotkey."""
        import numpy as np

        chunks: list[Any] = []
        started = time.monotonic()
        last_voice = started
        heard_voice = False
        while not self._wake_stop.is_set() and not self._shutdown.is_set():
            now = time.monotonic()
            if now - started > 15.0 or (not heard_voice and now - started > 6.0):
                break
            try:
                chunk = audio_queue.get(timeout=0.15)
            except queue.Empty:
                continue
            chunks.append(chunk)
            samples = chunk.reshape(-1)
            rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
            now = time.monotonic()
            if rms >= 0.01:
                heard_voice = True
                last_voice = now
            elif heard_voice and now - last_voice >= 1.1:
                break
        if self._wake_stop.is_set() or self._shutdown.is_set() or not chunks:
            return
        audio = np.concatenate(chunks, axis=0).reshape(-1).astype(np.float32, copy=False)
        self._status("transcribing", "Transcribing…")
        text = self._transcribe_audio(audio)
        if not self._wake_stop.is_set() and not self._shutdown.is_set():
            self._deliver_text(text)

    @staticmethod
    def _kokoro_cache_valid(path: Path, expected_size: int, expected_sha256: str) -> bool:
        try:
            if not path.is_file() or path.stat().st_size != expected_size:
                return False
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            return digest.hexdigest() == expected_sha256
        except OSError:
            return False

    def _download_kokoro_artifact(
        self,
        filename: str,
        url: str,
        expected_size: int,
        expected_sha256: str,
    ) -> Path:
        """Fetch one official Kokoro artifact without exposing partial files."""
        target = app_data_dir() / "models" / "kokoro" / filename
        with _KOKORO_DOWNLOAD_LOCK:
            if self._kokoro_cache_valid(target, expected_size, expected_sha256):
                return target
            if target.exists():
                quarantine = target.with_name(f"{target.name}.corrupt")
                quarantine.unlink(missing_ok=True)
                target.replace(quarantine)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._status("voice", f"Downloading Kokoro speech file {filename}…")
            handle, temporary = tempfile.mkstemp(
                prefix=f".{filename}.", suffix=".part", dir=target.parent
            )
            digest = hashlib.sha256()
            downloaded = 0
            try:
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "AETHER/1.0", "Accept": "application/octet-stream"},
                )
                with os.fdopen(handle, "wb") as stream:
                    with urllib.request.urlopen(request, timeout=60) as response:
                        while chunk := response.read(1024 * 1024):
                            if downloaded + len(chunk) > expected_size:
                                raise ValueError(f"download exceeded the expected {expected_size} bytes")
                            stream.write(chunk)
                            digest.update(chunk)
                            downloaded += len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                if downloaded != expected_size:
                    raise ValueError(
                        f"expected {expected_size} bytes but received {downloaded} bytes"
                    )
                actual_sha256 = digest.hexdigest()
                if actual_sha256 != expected_sha256:
                    raise ValueError(
                        f"SHA-256 mismatch (expected {expected_sha256}, received {actual_sha256})"
                    )
                os.replace(temporary, target)
            except Exception as exc:
                raise RuntimeError(
                    f"Could not download Kokoro speech file {filename!r} from {url}: {exc}"
                ) from exc
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self._status("voice", f"Kokoro speech file {filename} is ready.")
            return target

    def _get_kokoro(self) -> Any:
        with self._kokoro_lock:
            if self._kokoro is not None:
                return self._kokoro
            try:
                from kokoro_onnx import Kokoro
            except (ImportError, OSError) as exc:
                raise RuntimeError(
                    "Kokoro speech synthesis requires the optional 'kokoro-onnx' package."
                ) from exc

            artifacts = [
                self._download_kokoro_artifact(filename, url, size, sha256)
                for filename, url, size, sha256 in _KOKORO_ARTIFACTS
            ]
            try:
                # Positional paths work across kokoro-onnx releases. The official
                # v1.1 assets embed their vocabulary configuration in the ONNX graph.
                self._kokoro = Kokoro(*(str(path) for path in artifacts))
            except Exception as exc:
                raise RuntimeError(f"Could not load the local Kokoro speech model: {exc}") from exc
            return self._kokoro

    @staticmethod
    def _write_kokoro_wav(path: Path, samples: Any, sample_rate: Any) -> None:
        """Encode Kokoro's floating-point PCM using only NumPy and the stdlib."""
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("Kokoro audio playback requires the 'numpy' package.") from exc
        if not isinstance(sample_rate, int) or isinstance(sample_rate, bool) or sample_rate <= 0:
            raise RuntimeError(f"Kokoro returned an invalid audio sample rate: {sample_rate!r}.")
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim == 1:
            channels = 1
        elif audio.ndim == 2 and 1 <= audio.shape[1] <= 2:
            channels = int(audio.shape[1])
        else:
            raise RuntimeError(f"Kokoro returned an invalid audio shape: {audio.shape!r}.")
        if audio.size == 0 or not np.isfinite(audio).all():
            raise RuntimeError("Kokoro returned empty or non-finite audio.")
        pcm = (np.clip(audio, -1.0, 1.0) * 32_767).astype("<i2", copy=False)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(channels)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm.tobytes())

    def _synthesize_kokoro_and_play(self, text: str) -> None:
        temporary_root = app_data_dir() / "tmp"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="voice-", dir=temporary_root) as directory:
            wav_path = Path(directory) / "speech.wav"
            with self._kokoro_lock:
                voice = self._get_kokoro()
                samples, sample_rate = voice.create(
                    text,
                    voice="af_sarah",
                    speed=1.0,
                    lang="en-us",
                )
            self._write_kokoro_wav(wav_path, samples, sample_rate)
            self._play_wav(wav_path)

    @staticmethod
    def _voice_paths(voice_name: str) -> tuple[str, str]:
        match = _VOICE_NAME.fullmatch(voice_name)
        if match is None:
            raise ValueError(
                "piper_voice must be a voice ID such as 'en_US-lessac-medium' "
                "or a path to a local .onnx voice."
            )
        locale = match.group("locale")
        language = locale.split("_", 1)[0]
        stem = f"{language}/{locale}/{match.group('speaker')}/{match.group('quality')}/{voice_name}"
        return f"{stem}.onnx", f"{stem}.onnx.json"

    def _get_piper(self) -> Any:
        voice_name = self.settings.piper_voice.strip()
        if not voice_name:
            raise ValueError("piper_voice must not be empty.")
        with self._piper_lock:
            if self._piper is not None and self._piper_name == voice_name:
                return self._piper

            local = Path(voice_name).expanduser()
            if local.is_file() and local.suffix.lower() == ".onnx":
                model_path = local.resolve()
                config_path = Path(f"{model_path}.json")
                if not config_path.is_file():
                    raise FileNotFoundError(f"Missing Piper voice configuration: {config_path}")
            else:
                model_name, config_name = self._voice_paths(voice_name)
                root = app_data_dir() / "models" / "piper" / voice_name
                model_path = root / model_name
                config_path = root / config_name
                if not (
                    model_path.is_file()
                    and model_path.stat().st_size > 0
                    and config_path.is_file()
                    and config_path.stat().st_size > 0
                ):
                    try:
                        from huggingface_hub import hf_hub_download
                    except ImportError as exc:
                        raise RuntimeError(
                            "Piper voice downloads require the optional 'huggingface-hub' package."
                        ) from exc
                    root.mkdir(parents=True, exist_ok=True)
                    cache = app_data_dir() / "models" / "huggingface"
                    try:
                        for filename in (config_name, model_name):
                            hf_hub_download(
                                repo_id="rhasspy/piper-voices",
                                filename=filename,
                                revision="v1.0.0",
                                local_dir=root,
                                cache_dir=cache,
                            )
                    except Exception as exc:
                        raise RuntimeError(
                            f"Could not download Piper voice {voice_name!r}: {exc}"
                        ) from exc

            try:
                from piper import PiperVoice
            except (ImportError, OSError) as exc:
                raise RuntimeError(
                    "Offline speech synthesis requires the optional 'piper-tts' package."
                ) from exc
            try:
                self._piper = PiperVoice.load(
                    model_path=model_path, config_path=config_path, use_cuda=False
                )
                self._piper_name = voice_name
            except Exception as exc:
                raise RuntimeError(f"Could not load Piper voice {voice_name!r}: {exc}") from exc
            return self._piper

    def speak(self, text: str) -> None:
        """Queue non-blocking offline speech synthesis and playback."""
        cleaned = text.strip()
        if not cleaned:
            return
        if not self.settings.voice_enabled:
            self._status("voice", "Voice is disabled in settings.")
            return
        if self._shutdown.is_set():
            self._status("voice", "The voice pipeline has been shut down.")
            return
        with self._state_lock:
            if self._tts_thread is None or not self._tts_thread.is_alive():
                self._tts_thread = self._spawn("aether-speech", self._speech_worker)
            self._speech_queue.put(cleaned)

    def _speech_worker(self) -> None:
        while not self._shutdown.is_set():
            try:
                text = self._speech_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if text is None:
                self._speech_queue.task_done()
                break
            try:
                self._status("speaking", "Speaking…")
                self._synthesize_and_play(text)
            except Exception as exc:
                self._status("error", f"Speech synthesis failed: {exc}")
            finally:
                self._speech_queue.task_done()

    def _synthesize_piper_and_play(self, text: str) -> None:
        temporary_root = app_data_dir() / "tmp"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="voice-", dir=temporary_root) as directory:
            wav_path = Path(directory) / "speech.wav"
            # ONNX inference is serialized just like model loading.  This also
            # prevents a settings change from replacing a voice mid-synthesis.
            with self._piper_lock:
                voice = self._get_piper()
                with wave.open(str(wav_path), "wb") as wav_file:
                    # piper-tts renamed synthesize to synthesize_wav; support both
                    # APIs so existing offline installations remain usable.
                    if hasattr(voice, "synthesize_wav"):
                        voice.synthesize_wav(text, wav_file)
                    else:
                        voice.synthesize(text, wav_file)
            self._play_wav(wav_path)

    def _speak_windows_sapi(self, text: str) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Windows SAPI speech synthesis is only available on Windows.")
        try:
            import pyttsx3
        except (ImportError, OSError) as exc:
            raise RuntimeError(
                "Windows SAPI speech synthesis requires the optional 'pyttsx3' package."
            ) from exc

        engine: Any | None = None
        try:
            # Explicitly selecting sapi5 avoids pyttsx3's platform-specific
            # espeak fallback and uses the voice installed with Windows.
            engine = pyttsx3.init(driverName="sapi5")
            engine.say(text)
            engine.runAndWait()
        except Exception as exc:
            raise RuntimeError(f"Windows SAPI speech synthesis failed: {exc}") from exc
        finally:
            if engine is not None:
                try:
                    engine.stop()
                except Exception as exc:
                    self._status("audio", f"Could not stop the Windows SAPI engine cleanly: {exc}")

    def _synthesize_and_play(self, text: str) -> None:
        failures: list[tuple[str, Exception]] = []
        try:
            self._synthesize_kokoro_and_play(text)
            return
        except Exception as exc:
            failures.append(("Kokoro", exc))
            self._status("voice", f"Kokoro speech is unavailable ({exc}); trying Piper.")

        try:
            self._synthesize_piper_and_play(text)
            return
        except Exception as exc:
            failures.append(("Piper", exc))
            self._status("voice", f"Piper speech is unavailable ({exc}); trying Windows SAPI.")

        try:
            self._speak_windows_sapi(text)
            return
        except Exception as exc:
            failures.append(("Windows SAPI", exc))

        detail = "; ".join(f"{name}: {error}" for name, error in failures)
        error = RuntimeError(f"Every offline speech backend failed. {detail}")
        # Keep the immediate SAPI failure as the conventional exception cause;
        # its own import/runtime exception remains chained behind it.
        raise error from failures[-1][1]

    def _play_wav(self, path: Path) -> None:
        if sys.platform == "win32":
            import winsound

            winsound.PlaySound(str(path), winsound.SND_FILENAME)
            return

        # sounddevice is already a voice dependency and provides a straightforward
        # fallback for development on non-Windows hosts.
        import numpy as np
        import sounddevice as sd

        with wave.open(str(path), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            sample_rate = wav_file.getframerate()
            frames = wav_file.readframes(wav_file.getnframes())
        if sample_width != 2:
            raise RuntimeError(f"Unsupported Piper WAV sample width: {sample_width}")
        samples = np.frombuffer(frames, dtype=np.int16)
        if channels > 1:
            samples = samples.reshape(-1, channels)
        sd.play(samples, samplerate=sample_rate, blocking=True)

    def shutdown(self) -> None:
        """Stop audio, wake/TTS workers, and release loaded voice models."""
        if self._shutdown.is_set():
            return
        self._shutdown.set()
        self._wake_requested = False
        self._wake_stop.set()
        self._stop_recording(transcribe=False)
        self._speech_queue.put(None)
        if sys.platform == "win32":
            try:
                import winsound

                winsound.PlaySound(None, winsound.SND_PURGE)
            except (ImportError, RuntimeError) as exc:
                self._status("audio", f"Windows audio stop was unavailable: {exc}")
        else:
            try:
                import sounddevice as sd

                sd.stop()
            except (ImportError, OSError, RuntimeError) as exc:
                self._status("audio", f"Audio playback stop was unavailable: {exc}")

        current = threading.current_thread()
        threads: list[threading.Thread] = []
        if self._wake_thread is not None and self._wake_thread is not current:
            threads.append(self._wake_thread)
        if self._tts_thread is not None and self._tts_thread is not current:
            threads.append(self._tts_thread)
        with self._workers_lock:
            threads.extend(
                worker
                for worker in self._workers
                if worker is not current and worker not in threads
            )
        for thread in threads:
            thread.join(timeout=3.0)
        with self._whisper_lock:
            self._whisper = None
            self._whisper_name = None
        with self._kokoro_lock:
            self._kokoro = None
        with self._piper_lock:
            self._piper = None
            self._piper_name = None
