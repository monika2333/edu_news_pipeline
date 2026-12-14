from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor as _ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from time import perf_counter
from typing import Any, Callable, Iterable, Optional, TypeVar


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


def log_info(worker: str, message: str) -> None:
    print(f"[{worker}] {message}")


def log_error(worker: str, item: str, error: Exception) -> None:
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
    "take_unseen",
    "worker_session",
]
