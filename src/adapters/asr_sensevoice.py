"""Speech-to-text for video news via SenseVoice-Small (sherpa-onnx, CPU only).

The heavy dependencies (``sherpa_onnx`` for the model, ``av`` for decoding the
video's audio track) are imported lazily so that the crawler, CI and tests keep
working on machines without them; :func:`get_transcriber` then returns ``None``
and callers fall back to the text they already have.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import requests

LOGGER = logging.getLogger(__name__)

SAMPLE_RATE = 16000
MODEL_FILENAME = "model.int8.onnx"
TOKENS_FILENAME = "tokens.txt"
DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "sensevoice"
HF_MODEL_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"

# SenseVoice works best on utterances shorter than ~30 s. Without a VAD model we
# cut long audio at the quietest moment inside a window, so a cut rarely lands
# in the middle of a word.
CHUNK_MIN_SECONDS = 15.0
CHUNK_MAX_SECONDS = 28.0
SILENCE_FRAME_SECONDS = 0.1

DOWNLOAD_CHUNK_BYTES = 1 << 20

# 下载的视频只作为转写的一次性输入，转完即删。进程被强杀或断电时 finally
# 跑不到，临时目录里会留下一个几十到几百 MB 的 mp4；下次真正加载转写器时
# 清掉超过这个时长的残留（正在被其它进程占用的删不掉，留给下一轮）。
DOWNLOAD_TEMP_PREFIX = "btime_asr_"
DOWNLOAD_TEMP_SUFFIX = ".mp4"
STALE_DOWNLOAD_SECONDS = 6 * 60 * 60


class TranscriptionError(RuntimeError):
    """Raised when a video could not be downloaded, decoded or recognised."""


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        return int(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except ValueError:
        return default


def model_dir() -> Path:
    configured = (os.getenv("ASR_SENSEVOICE_MODEL_DIR") or "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_MODEL_DIR


def split_points(samples: Sequence[float], sample_rate: int = SAMPLE_RATE) -> list[int]:
    """Return sample offsets where long audio should be cut.

    Each cut is placed at the quietest ``SILENCE_FRAME_SECONDS`` frame between
    ``CHUNK_MIN_SECONDS`` and ``CHUNK_MAX_SECONDS`` after the previous cut.
    """

    import numpy as np

    audio = np.asarray(samples, dtype=np.float32)
    total = int(audio.shape[0])
    frame = max(1, int(sample_rate * SILENCE_FRAME_SECONDS))
    min_len = int(sample_rate * CHUNK_MIN_SECONDS)
    max_len = int(sample_rate * CHUNK_MAX_SECONDS)
    cuts: list[int] = []
    start = 0
    while total - start > max_len:
        window_start = start + min_len
        window_end = start + max_len
        best_offset = window_end
        best_energy: Optional[float] = None
        for offset in range(window_start, window_end - frame + 1, frame):
            energy = float(np.mean(audio[offset : offset + frame] ** 2))
            if best_energy is None or energy < best_energy:
                best_energy = energy
                best_offset = offset + frame // 2
        cuts.append(best_offset)
        start = best_offset
    return cuts


_SENTENCE_END = re.compile(r"(?<=[。！？!?])")


def format_paragraphs(text: str, *, target_chars: int = 200) -> list[str]:
    """Group recognised sentences into paragraphs of roughly ``target_chars``."""

    sentences = [part.strip() for part in _SENTENCE_END.split(text or "") if part.strip()]
    paragraphs: list[str] = []
    current = ""
    for sentence in sentences:
        current += sentence
        if len(current) >= target_chars:
            paragraphs.append(current)
            current = ""
    if current:
        paragraphs.append(current)
    return paragraphs


@dataclass
class Transcriber:
    """Wraps a sherpa-onnx offline recognizer; ``recognize`` maps one chunk to text."""

    recognize: Callable[[Any], str]
    max_seconds: int

    def transcribe_samples(self, samples: Any, sample_rate: int = SAMPLE_RATE) -> str:
        bounds = [0, *split_points(samples, sample_rate), len(samples)]
        parts: list[str] = []
        for begin, end in zip(bounds, bounds[1:]):
            if end <= begin:
                continue
            text = (self.recognize(samples[begin:end]) or "").strip()
            if text:
                parts.append(text)
        return "".join(parts)

    def transcribe_url(
        self,
        url: str,
        *,
        session: Optional[requests.Session] = None,
        timeout: float = 60,
    ) -> str:
        """Download a video, decode its audio and return the transcript."""

        http = session or requests.Session()
        fd, path = tempfile.mkstemp(
            prefix=DOWNLOAD_TEMP_PREFIX,
            suffix=DOWNLOAD_TEMP_SUFFIX,
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                try:
                    with http.get(url, stream=True, timeout=timeout) as response:
                        response.raise_for_status()
                        for block in response.iter_content(DOWNLOAD_CHUNK_BYTES):
                            if block:
                                handle.write(block)
                except requests.RequestException as exc:
                    raise TranscriptionError(f"视频下载失败：{exc}") from exc
            samples = decode_audio(path, max_seconds=self.max_seconds)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        if len(samples) == 0:
            raise TranscriptionError("视频里没有可识别的音轨")
        return self.transcribe_samples(samples)


def decode_audio(path: str, *, max_seconds: Optional[int] = None) -> Any:
    """Decode a media file's first audio stream to 16 kHz mono float32 samples."""

    import av
    import numpy as np

    limit = int(max_seconds * SAMPLE_RATE) if max_seconds else None
    chunks: list[Any] = []
    collected = 0
    try:
        with av.open(path) as container:
            if not container.streams.audio:
                return np.zeros(0, dtype=np.float32)
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
            for packet_frame in container.decode(stream):
                for frame in resampler.resample(packet_frame):
                    data = frame.to_ndarray().reshape(-1)
                    chunks.append(data)
                    collected += data.shape[0]
                if limit is not None and collected >= limit:
                    break
            for frame in resampler.resample(None):
                chunks.append(frame.to_ndarray().reshape(-1))
    except (av.error.FFmpegError, OSError) as exc:
        raise TranscriptionError(f"音频解码失败：{exc}") from exc
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    audio = np.concatenate(chunks).astype(np.float32, copy=False)
    return audio[:limit] if limit is not None else audio


_TRANSCRIBER: Optional[Transcriber] = None
_TRANSCRIBER_LOADED = False
_TRANSCRIBER_LOCK = threading.Lock()


def cleanup_stale_downloads(
    directory: Optional[Path] = None,
    *,
    max_age_seconds: int = STALE_DOWNLOAD_SECONDS,
    now: Optional[float] = None,
) -> int:
    """Remove video downloads that a crashed run left behind; return the count.

    Only files this module created (``btime_asr_*.mp4``) are considered, and only
    when they are older than ``max_age_seconds``. Files still held by a running
    process cannot be deleted on Windows; that is expected and logged, not raised.
    """

    target = Path(directory) if directory is not None else Path(tempfile.gettempdir())
    cutoff = (time.time() if now is None else now) - max_age_seconds
    try:
        candidates = list(target.glob(f"{DOWNLOAD_TEMP_PREFIX}*{DOWNLOAD_TEMP_SUFFIX}"))
    except OSError as exc:
        LOGGER.warning("Could not scan %s for stale video downloads: %s", target, exc)
        return 0

    removed = 0
    for path in candidates:
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            LOGGER.info("Could not remove stale video download %s: %s", path, exc)
    return removed


def _load_transcriber() -> Optional[Transcriber]:
    if not _env_flag("BTIME_ASR_ENABLED", True):
        LOGGER.info("Video transcription disabled by BTIME_ASR_ENABLED.")
        return None
    directory = model_dir()
    model_path = directory / MODEL_FILENAME
    tokens_path = directory / TOKENS_FILENAME
    if not (model_path.is_file() and tokens_path.is_file()):
        LOGGER.warning(
            "SenseVoice model not found in %s; video news keeps its page text only. "
            "Run `python -m scripts.download_asr_model` to install it.",
            directory,
        )
        return None
    try:
        import av  # noqa: F401  # decoding dependency, checked up front
        import sherpa_onnx
    except ImportError as exc:
        LOGGER.warning("Video transcription unavailable (%s); install sherpa-onnx and av.", exc)
        return None

    removed = cleanup_stale_downloads()
    if removed:
        LOGGER.info("Removed %s stale video download(s) left by an earlier run.", removed)

    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_path),
        tokens=str(tokens_path),
        num_threads=max(1, _env_int("ASR_NUM_THREADS", 4)),
        use_itn=True,
        language="zh",
    )

    def recognize(chunk: Any) -> str:
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, chunk)
        recognizer.decode_stream(stream)
        return str(stream.result.text or "")

    return Transcriber(
        recognize=recognize,
        max_seconds=max(60, _env_int("BTIME_ASR_MAX_SECONDS", 900)),
    )


def get_transcriber() -> Optional[Transcriber]:
    """Return the shared transcriber, or ``None`` when ASR is off or not installed."""

    global _TRANSCRIBER, _TRANSCRIBER_LOADED
    with _TRANSCRIBER_LOCK:
        if not _TRANSCRIBER_LOADED:
            try:
                _TRANSCRIBER = _load_transcriber()
            except Exception:
                LOGGER.exception("Failed to load the SenseVoice model.")
                _TRANSCRIBER = None
            _TRANSCRIBER_LOADED = True
        return _TRANSCRIBER


__all__ = [
    "DEFAULT_MODEL_DIR",
    "HF_MODEL_REPO",
    "MODEL_FILENAME",
    "SAMPLE_RATE",
    "TOKENS_FILENAME",
    "Transcriber",
    "TranscriptionError",
    "cleanup_stale_downloads",
    "decode_audio",
    "format_paragraphs",
    "get_transcriber",
    "model_dir",
    "split_points",
]
