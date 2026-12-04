from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.adapters import asr_sensevoice as asr


SR = asr.SAMPLE_RATE


def _tone(seconds: float) -> np.ndarray:
    t = np.arange(int(seconds * SR), dtype=np.float32) / SR
    return (0.5 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_short_audio_is_not_split() -> None:
    assert asr.split_points(_tone(asr.CHUNK_MAX_SECONDS - 1)) == []


def test_long_audio_is_cut_at_the_quiet_gap_inside_the_window() -> None:
    audio = _tone(60)
    gap_start, gap_end = int(20 * SR), int(20.5 * SR)
    audio[gap_start:gap_end] = 0.0

    cuts = asr.split_points(audio)

    assert gap_start <= cuts[0] <= gap_end
    bounds = [0, *cuts, len(audio)]
    for begin, end in zip(bounds, bounds[1:]):
        assert end - begin <= asr.CHUNK_MAX_SECONDS * SR
    assert all(end > begin for begin, end in zip(bounds, bounds[1:]))


def test_transcribe_samples_joins_chunk_texts_in_order() -> None:
    audio = _tone(70)
    calls: list[int] = []

    def recognize(chunk: Any) -> str:
        calls.append(len(chunk))
        return f"第{len(calls)}段。"

    transcriber = asr.Transcriber(recognize=recognize, max_seconds=900)
    text = transcriber.transcribe_samples(audio)

    assert sum(calls) == len(audio)
    assert len(calls) >= 3
    assert text == "".join(f"第{i}段。" for i in range(1, len(calls) + 1))


def test_format_paragraphs_groups_sentences() -> None:
    sentence = "这是一句十个字的话。"
    paragraphs = asr.format_paragraphs(sentence * 50, target_chars=100)

    assert all(p.endswith("。") for p in paragraphs)
    assert "".join(paragraphs) == sentence * 50
    assert len(paragraphs) == 5
    assert asr.format_paragraphs("  ") == []


def test_missing_model_disables_transcription(monkeypatch: Any, tmp_path: Any) -> None:
    monkeypatch.setenv("ASR_SENSEVOICE_MODEL_DIR", str(tmp_path))
    monkeypatch.delenv("BTIME_ASR_ENABLED", raising=False)

    assert asr._load_transcriber() is None


def test_env_switch_disables_transcription(monkeypatch: Any, tmp_path: Any) -> None:
    (tmp_path / asr.MODEL_FILENAME).write_bytes(b"x")
    (tmp_path / asr.TOKENS_FILENAME).write_text("x")
    monkeypatch.setenv("ASR_SENSEVOICE_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("BTIME_ASR_ENABLED", "0")

    assert asr._load_transcriber() is None


def test_transcribe_url_deletes_the_downloaded_video(monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_content(self, _size: int) -> list[bytes]:
            return [b"fake-mp4"]

    class FakeSession:
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            seen["url"] = url
            seen["stream"] = kwargs.get("stream")
            return FakeResponse()

    def fake_decode(path: str, *, max_seconds: Any = None) -> np.ndarray:
        seen["path"] = path
        seen["max_seconds"] = max_seconds
        with open(path, "rb") as handle:
            seen["bytes"] = handle.read()
        return _tone(3)

    monkeypatch.setattr(asr, "decode_audio", fake_decode)
    transcriber = asr.Transcriber(recognize=lambda chunk: "内容。", max_seconds=600)

    text = transcriber.transcribe_url("https://mp4.example/v.mp4", session=FakeSession())

    assert text == "内容。"
    assert seen["url"] == "https://mp4.example/v.mp4"
    assert seen["stream"] is True
    assert seen["bytes"] == b"fake-mp4"
    assert seen["max_seconds"] == 600
    import os

    assert not os.path.exists(seen["path"])


def test_transcribe_url_rejects_silent_video(monkeypatch: Any) -> None:
    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_content(self, _size: int) -> list[bytes]:
            return [b"x"]

    class FakeSession:
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(asr, "decode_audio", lambda path, max_seconds=None: np.zeros(0, np.float32))
    transcriber = asr.Transcriber(recognize=lambda chunk: "x", max_seconds=600)

    with pytest.raises(asr.TranscriptionError):
        transcriber.transcribe_url("https://mp4.example/v.mp4", session=FakeSession())


def test_cleanup_removes_only_stale_downloads(tmp_path: Any) -> None:
    now = 1_000_000.0
    stale = tmp_path / "btime_asr_stale.mp4"
    fresh = tmp_path / "btime_asr_fresh.mp4"
    foreign = tmp_path / "other.mp4"
    for path in (stale, fresh, foreign):
        path.write_bytes(b"x")
    os.utime(stale, (now - 7 * 3600, now - 7 * 3600))
    os.utime(fresh, (now - 60, now - 60))
    os.utime(foreign, (now - 7 * 3600, now - 7 * 3600))

    removed = asr.cleanup_stale_downloads(tmp_path, now=now)

    assert removed == 1
    assert not stale.exists()
    assert fresh.exists()
    assert foreign.exists()


def test_cleanup_keeps_files_it_cannot_delete(tmp_path: Any, monkeypatch: Any) -> None:
    locked = tmp_path / "btime_asr_locked.mp4"
    locked.write_bytes(b"x")
    os.utime(locked, (0, 0))

    def deny(self: Path, *args: Any, **kwargs: Any) -> None:
        raise PermissionError("file is in use")

    monkeypatch.setattr(Path, "unlink", deny)

    removed = asr.cleanup_stale_downloads(tmp_path, now=asr.STALE_DOWNLOAD_SECONDS + 60)

    assert removed == 0
    assert locked.exists()


class _FakeOfflineRecognizer:
    @classmethod
    def from_sense_voice(cls, **kwargs: Any) -> "_FakeOfflineRecognizer":
        return cls()


def test_loading_the_transcriber_sweeps_stale_downloads(monkeypatch: Any, tmp_path: Any) -> None:
    (tmp_path / asr.MODEL_FILENAME).write_bytes(b"x")
    (tmp_path / asr.TOKENS_FILENAME).write_text("x")
    monkeypatch.setenv("ASR_SENSEVOICE_MODEL_DIR", str(tmp_path))
    monkeypatch.delenv("BTIME_ASR_ENABLED", raising=False)
    sweeps: list[int] = []
    monkeypatch.setattr(
        asr,
        "cleanup_stale_downloads",
        lambda *args, **kwargs: sweeps.append(1) or 0,
    )
    fake_sherpa = types.ModuleType("sherpa_onnx")
    fake_sherpa.OfflineRecognizer = _FakeOfflineRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", fake_sherpa)
    monkeypatch.setitem(sys.modules, "av", types.ModuleType("av"))

    assert asr._load_transcriber() is not None
    assert sweeps == [1]
