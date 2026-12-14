from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor as _ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import Lock
from time import perf_counter
from typing import Any, Callable, Iterable, Iterator, Optional, TypeVar


_T = TypeVar("_T")


class ContextPropagatingThreadPoolExecutor(_ThreadPoolExecutor):
    """Run each submitted callable in a copy of the submitting context."""

    def submit(
        self,
        fn: Callable[..., _T],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Future[_T]:
        context = copy_context()
        return super().submit(context.run, fn, *args, **kwargs)


def fetch_size_with_seen(limit: int, seen_ids: Optional[set[str]]) -> int:
    """流水并行时多取 ``len(seen_ids)`` 条，过滤掉本轮已处理过的仍能凑满一批。"""
    return limit + (len(seen_ids) if seen_ids else 0)


def take_unseen(
    rows: Iterable[_T],
    seen_ids: Optional[set[str]],
    limit: Optional[int],
    key: Callable[[_T], str],
) -> list[_T]:
    """从取回的待处理行里挑本轮没处理过的，最多 ``limit`` 条，并记入 ``seen_ids``。

    ``seen_ids`` 为 None（串行模式）时原样返回。流水并行下同一步每批都会重新
    取待处理，处理失败仍留在待处理的行（失败重试、限流退回、排在队首的坏稿）
    会被一再取回；按 id 去重保证每条在一轮里最多处理一次，步骤必定收工，
    也不会被队首卡住的几条挡住后面的稿件。没处理成的下一轮再试。
    """
    if seen_ids is None:
        return list(rows)
    picked: list[_T] = []
    for row in rows:
        if limit is not None and len(picked) >= limit:
            break
        row_id = key(row)
        if row_id in seen_ids:
            continue
        seen_ids.add(row_id)
        picked.append(row)
    return picked


class StreamLogState:
    """流水并行期间的安静日志：只统计各步出错条数，供进度看板展示。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._errors: dict[str, int] = {}

    @staticmethod
    def _key(worker: str) -> str:
        return worker.replace("-", "_")

    def record_error(self, worker: str) -> None:
        key = self._key(worker)
        with self._lock:
            self._errors[key] = self._errors.get(key, 0) + 1

    def errors_for(self, worker: str) -> int:
        with self._lock:
            return self._errors.get(self._key(worker), 0)


_STREAM_LOG: ContextVar[Optional[StreamLogState]] = ContextVar("stream_log", default=None)

# 安静模式下仍要显示的 log_info：出错与需要人工留意的告警。逐条 OK、
# start/finished、每批 result 汇总、空批次提示一律不打——六步交错输出时
# 这些行让日志无法阅读（2026-12-14 用户拍板，不另存明细文件）。
_QUIET_KEEP_PREFIXES = ("ERROR", "WARNING", "GATE EXHAUSTED", "GATE FALLBACK")


@contextmanager
def quiet_stream_logging() -> Iterator[StreamLogState]:
    """在本上下文（及经 ContextPropagatingThreadPoolExecutor 派生的线程）里启用安静日志。"""

    state = StreamLogState()
    token = _STREAM_LOG.set(state)
    try:
        yield state
    finally:
        _STREAM_LOG.reset(token)


def log_info(worker: str, message: str) -> None:
    if _STREAM_LOG.get() is not None and not message.startswith(_QUIET_KEEP_PREFIXES):
        return
    print(f"[{worker}] {message}")


def log_error(worker: str, item: str, error: Exception) -> None:
    state = _STREAM_LOG.get()
    if state is not None:
        state.record_error(worker)
    log_info(worker, f"ERROR {item}: {error}")


def log_summary(worker: str, *, ok: int, failed: int, skipped: Optional[int] = None) -> None:
    parts = [f"ok={ok}", f"failed={failed}"]
    if skipped is not None:
        parts.append(f"skipped={skipped}")
    log_info(worker, "result: " + " ".join(parts))


@contextmanager
def worker_session(worker: str, *, limit: Optional[int] = None) -> None:
    start = perf_counter()
    limit_note = f" (limit={limit})" if limit is not None else ""
    log_info(worker, f"start{limit_note}")
    try:
        yield
    finally:
        elapsed = perf_counter() - start
        log_info(worker, f"finished in {elapsed:.2f}s")


__all__ = [
    "ContextPropagatingThreadPoolExecutor",
    "fetch_size_with_seen",
    "log_error",
    "log_info",
    "log_summary",
    "quiet_stream_logging",
    "StreamLogState",
    "take_unseen",
    "worker_session",
]
