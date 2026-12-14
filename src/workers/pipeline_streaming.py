from __future__ import annotations

import threading
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

from src.workers import ContextPropagatingThreadPoolExecutor

# 处理一小批、返回本批新取到的条数。worker 按本轮「已处理 id」集合去重，
# 同一条一轮里最多处理一次，所以返回 0 就表示本步此刻没有新活：队列空了，
# 或者剩下的都是本轮已经试过、仍留在待处理的（失败重试、限流退回）。
# 返回值绝不能把同一批反复取回的行算进去，否则循环永不结束。
BatchRunner = Callable[[int], int]


@dataclass(frozen=True)
class StreamStage:
    name: str
    run_batch: BatchRunner
    batch_size: Optional[int] = None


@dataclass
class StreamStageOutcome:
    name: str
    started_at: datetime
    finished_at: datetime
    batches: int
    progressed: int
    error: Optional[str] = None

    @property
    def succeeded(self) -> bool:
        return self.error is None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _log(message: str) -> None:
    print(f"[pipeline] {message}")


def run_streaming_stages(
    stages: Sequence[StreamStage],
    *,
    batch_size: int,
    poll_seconds: float,
) -> list[StreamStageOutcome]:
    """把相邻的处理步骤同时跑起来，像流水线一样逐批向下游传递。

    每一步在自己的线程里循环：取一小批、处理、写库，接着取下一批，
    所以上游刚写进去的文章，下游下一圈就能拿到，不必等上游整步结束。

    收工条件：本步上游（排在它前面的所有步骤）都已结束，且本步再取
    一批时没有任何推进。「上游是否结束」在取批之前读取，保证上游最后
    写入的那批一定会被再看一次。上游未结束而本步暂时无事可做时，等
    ``poll_seconds`` 或上游结束（以先到者为准）再取。

    各步取的是不同状态的行，互不抢同一篇；每步只有一个循环，同一步内
    不会重复请求模型。某步抛异常只结束它自己（视同已结束），下游照常
    把已有的待处理清完。
    """

    if not stages:
        return []
    done_events = [threading.Event() for _ in stages]

    def _loop(index: int) -> StreamStageOutcome:
        stage = stages[index]
        size = max(1, stage.batch_size or batch_size)
        upstream = done_events[:index]
        started = _utcnow()
        batches = 0
        progressed_total = 0
        error: Optional[str] = None
        try:
            while True:
                upstream_done = all(event.is_set() for event in upstream)
                progressed = stage.run_batch(size)
                batches += 1
                if progressed > 0:
                    progressed_total += progressed
                    continue
                if upstream_done:
                    break
                done_events[index - 1].wait(poll_seconds)
        except Exception as exc:  # 单步失败不拖垮其他步骤
            error = "".join(traceback.format_exception(exc)).rstrip()
        finally:
            done_events[index].set()
        finished = _utcnow()
        state = "failed" if error else "done"
        _log(
            f"stream {stage.name} {state}: batches={batches} "
            f"progressed={progressed_total} ({(finished - started).total_seconds():.1f}s)"
        )
        return StreamStageOutcome(
            name=stage.name,
            started_at=started,
            finished_at=finished,
            batches=batches,
            progressed=progressed_total,
            error=error,
        )

    _log(
        "streaming stages: "
        + " -> ".join(stage.name for stage in stages)
        + f" (batch={batch_size})"
    )
    with ContextPropagatingThreadPoolExecutor(max_workers=len(stages)) as pool:
        futures = [pool.submit(_loop, index) for index in range(len(stages))]
        return [future.result() for future in futures]


__all__ = [
    "BatchRunner",
    "StreamStage",
    "StreamStageOutcome",
    "run_streaming_stages",
]
