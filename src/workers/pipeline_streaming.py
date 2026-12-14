from __future__ import annotations

import sys
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from time import perf_counter
from typing import Callable, Optional, Sequence

from src.workers import (
    ContextPropagatingThreadPoolExecutor,
    StreamLogState,
    quiet_stream_logging,
)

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
    # 进度看板与汇总表上显示的中文名；缺省用 name。
    label: Optional[str] = None
    # 收工后要写进本轮运行记录的产物（例如报送查重命中数）。
    artifacts: Optional[Callable[[], dict[str, str]]] = None

    @property
    def display_name(self) -> str:
        return self.label or self.name


@dataclass
class StreamStageOutcome:
    name: str
    started_at: datetime
    finished_at: datetime
    batches: int
    progressed: int
    error: Optional[str] = None
    errors_logged: int = 0

    @property
    def succeeded(self) -> bool:
        return self.error is None


@dataclass
class _LiveStage:
    progressed: int = 0
    state: str = "running"  # running / done / failed


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _emit(line: str) -> None:
    """打印一行；控制台编码（Windows 计划任务下常是 GBK）写不出的字符替换掉。

    这里的输出是旁路信息，任何打印失败都不能打断流水线或让看板线程退出。
    """
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        safe = line.encode(encoding, errors="replace").decode(encoding, errors="replace")
        try:
            print(safe, flush=True)
        except Exception:  # 旁路输出，失败就算了
            pass
    except Exception:  # 旁路输出，失败就算了
        pass


def _say(message: str) -> None:
    _emit(f"[流水并行] {message}")


def _format_duration(seconds: float) -> str:
    total = int(round(seconds))
    minutes, secs = divmod(total, 60)
    if minutes:
        return f"{minutes}分{secs:02d}秒"
    return f"{secs}秒"


# 只用 GBK 也能编码的字符：生产计划任务的控制台是 GBK，✓/✗ 会抛
# UnicodeEncodeError（2026-12-14 踩到，看板线程直接退出）。
_STATE_MARK = {"running": "", "done": " √", "failed": " ×"}


def _board_line(
    stages: Sequence[StreamStage],
    live: Sequence[_LiveStage],
    log_state: StreamLogState,
) -> str:
    parts = [
        f"{stage.display_name} {item.progressed}{_STATE_MARK[item.state]}"
        for stage, item in zip(stages, live)
    ]
    errors = sum(log_state.errors_for(stage.name) for stage in stages)
    clock = datetime.now().strftime("%H:%M:%S")
    return f"[进度 {clock}] " + " | ".join(parts) + f" | 出错 {errors}"


def _print_summary(
    stages: Sequence[StreamStage],
    outcomes: Sequence[StreamStageOutcome],
    elapsed: float,
) -> None:
    _say(f"全部完成，用时 {_format_duration(elapsed)}")
    for stage, outcome in zip(stages, outcomes):
        seconds = (outcome.finished_at - outcome.started_at).total_seconds()
        line = (
            f"  {stage.display_name}：处理 {outcome.progressed} 条，"
            f"出错 {outcome.errors_logged} 条，用时 {_format_duration(seconds)}"
        )
        if outcome.error:
            first_line = outcome.error.strip().splitlines()[-1]
            line += f"，异常中止：{first_line}"
        _emit(line)


def run_streaming_stages(
    stages: Sequence[StreamStage],
    *,
    batch_size: int,
    poll_seconds: float,
    progress_seconds: float = 30.0,
) -> list[StreamStageOutcome]:
    """把相邻的处理步骤同时跑起来，像流水线一样逐批向下游传递。

    每一步在自己的线程里循环：取一小批、处理、写库，接着取下一批，
    所以上游刚写进去的文章，下游下一圈就能拿到，不必等上游整步结束。

    收工条件：本步上游（排在它前面的所有步骤）都已结束，且本步再取
    一批时没有新行。「上游是否结束」在取批之前读取，保证上游最后
    写入的那批一定会被再看一次。上游未结束而本步暂时无事可做时，等
    ``poll_seconds`` 或上游结束（以先到者为准）再取。

    各步取的是不同状态的行，互不抢同一篇；每步只有一个循环，同一步内
    不会重复请求模型。某步抛异常只结束它自己（视同已结束），下游照常
    把已有的待处理清完。

    日志：期间 worker 的逐条/每批输出被关掉（见 ``quiet_stream_logging``），
    只留出错行；每 ``progress_seconds`` 打一行进度看板，结束时打汇总。
    """

    if not stages:
        return []
    done_events = [threading.Event() for _ in stages]
    live = [_LiveStage() for _ in stages]

    def _loop(index: int, log_state: StreamLogState) -> StreamStageOutcome:
        stage = stages[index]
        size = max(1, stage.batch_size or batch_size)
        upstream = done_events[:index]
        started = _utcnow()
        batches = 0
        error: Optional[str] = None
        try:
            while True:
                upstream_done = all(event.is_set() for event in upstream)
                progressed = stage.run_batch(size)
                batches += 1
                if progressed > 0:
                    live[index].progressed += progressed
                    continue
                if upstream_done:
                    break
                done_events[index - 1].wait(poll_seconds)
        except Exception as exc:  # 单步失败不拖垮其他步骤
            error = "".join(traceback.format_exception(exc)).rstrip()
            first_line = error.splitlines()[-1] if error else type(exc).__name__
            _say(f"{stage.display_name} 异常中止：{first_line}")
        finally:
            live[index].state = "failed" if error else "done"
            done_events[index].set()
        return StreamStageOutcome(
            name=stage.name,
            started_at=started,
            finished_at=_utcnow(),
            batches=batches,
            progressed=live[index].progressed,
            error=error,
            errors_logged=log_state.errors_for(stage.name),
        )

    _say(
        "开始："
        + " → ".join(stage.display_name for stage in stages)
        + f"（每批 {batch_size} 条，每 {int(progress_seconds)} 秒报一次进度）"
    )
    started = perf_counter()
    with quiet_stream_logging() as log_state:
        stop_board = threading.Event()

        def _board() -> None:
            while not stop_board.wait(progress_seconds):
                _emit(_board_line(stages, live, log_state))

        board = threading.Thread(target=_board, name="stream-progress", daemon=True)
        board.start()
        try:
            with ContextPropagatingThreadPoolExecutor(max_workers=len(stages)) as pool:
                futures = [
                    pool.submit(_loop, index, log_state) for index in range(len(stages))
                ]
                outcomes = [future.result() for future in futures]
        finally:
            stop_board.set()
            board.join()
    _print_summary(stages, outcomes, perf_counter() - started)
    return outcomes


__all__ = [
    "BatchRunner",
    "StreamStage",
    "StreamStageOutcome",
    "run_streaming_stages",
]
