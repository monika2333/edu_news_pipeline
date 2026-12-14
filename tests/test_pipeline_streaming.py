from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

from scripts import run_pipeline_once as runner
from src.workers.pipeline_streaming import StreamStage, run_streaming_stages


class _Queue:
    """线程安全的待处理队列，模拟按状态取行的数据库表。"""

    def __init__(self, items: list[int] | None = None) -> None:
        self._items = list(items or [])
        self._lock = threading.Lock()

    def put(self, items: list[int]) -> None:
        with self._lock:
            self._items.extend(items)

    def take(self, limit: int) -> list[int]:
        with self._lock:
            batch = self._items[:limit]
            del self._items[:limit]
            return batch

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def test_downstream_starts_before_upstream_finishes() -> None:
    scored = _Queue()
    upstream_pending = _Queue(list(range(30)))
    summarized: list[int] = []
    first_summary_seen = threading.Event()
    upstream_finished_when_first_summary: list[bool] = []
    upstream_done = threading.Event()

    def score(limit: int) -> int:
        batch = upstream_pending.take(limit)
        if not batch:
            upstream_done.set()
            return 0
        scored.put(batch)
        # 第一批写入后等下游拿到再继续，证明下游不必等上游整步结束。
        first_summary_seen.wait(timeout=2)
        return len(batch)

    def summarize(limit: int) -> int:
        batch = scored.take(limit)
        if batch and not first_summary_seen.is_set():
            upstream_finished_when_first_summary.append(upstream_done.is_set())
            first_summary_seen.set()
        summarized.extend(batch)
        return len(batch)

    outcomes = run_streaming_stages(
        [StreamStage("score", score), StreamStage("summarize", summarize)],
        batch_size=10,
        poll_seconds=0.01,
    )

    assert upstream_finished_when_first_summary == [False]
    assert sorted(summarized) == list(range(30))
    assert [outcome.name for outcome in outcomes] == ["score", "summarize"]
    assert all(outcome.succeeded for outcome in outcomes)


def test_three_stage_chain_drains_everything_in_order() -> None:
    q0 = _Queue(list(range(25)))
    q1 = _Queue()
    q2 = _Queue()
    done: list[int] = []

    def mover(source: _Queue, target: Any) -> Any:
        def _run(limit: int) -> int:
            batch = source.take(limit)
            if isinstance(target, _Queue):
                target.put(batch)
            else:
                target.extend(batch)
            return len(batch)

        return _run

    outcomes = run_streaming_stages(
        [
            StreamStage("a", mover(q0, q1)),
            StreamStage("b", mover(q1, q2)),
            StreamStage("c", mover(q2, done)),
        ],
        batch_size=4,
        poll_seconds=0.01,
    )

    assert sorted(done) == list(range(25))
    assert [outcome.progressed for outcome in outcomes] == [25, 25, 25]


def test_stage_stops_when_only_requeued_items_remain() -> None:
    calls = {"count": 0}

    def stuck(limit: int) -> int:
        # 模拟系统性错误/429：每次都取到同一批，但没有任何一篇离开队列。
        calls["count"] += 1
        return 0

    outcomes = run_streaming_stages(
        [StreamStage("upstream", lambda limit: 0), StreamStage("stuck", stuck)],
        batch_size=5,
        poll_seconds=0.01,
    )

    assert outcomes[1].succeeded
    assert outcomes[1].progressed == 0
    assert calls["count"] >= 1
    assert calls["count"] < 50


def test_failed_stage_does_not_block_downstream() -> None:
    pending = _Queue([1, 2, 3])
    drained: list[int] = []

    def broken(limit: int) -> int:
        raise RuntimeError("quota exhausted")

    def downstream(limit: int) -> int:
        batch = pending.take(limit)
        drained.extend(batch)
        return len(batch)

    outcomes = run_streaming_stages(
        [StreamStage("broken", broken), StreamStage("downstream", downstream)],
        batch_size=2,
        poll_seconds=0.01,
    )

    assert not outcomes[0].succeeded
    assert "quota exhausted" in (outcomes[0].error or "")
    assert outcomes[1].succeeded
    assert drained == [1, 2, 3]


def _adapter() -> Any:
    class _Process:
        def __init__(self) -> None:
            self.steps: list[dict[str, Any]] = []
            self.finishes: list[dict[str, Any]] = []

        def record_pipeline_run_start(self, **_kwargs: Any) -> None:
            return None

        def record_pipeline_run_step(self, **kwargs: Any) -> None:
            self.steps.append(kwargs)

        def finalize_pipeline_run(self, **kwargs: Any) -> None:
            self.finishes.append(kwargs)

    app_config = SimpleNamespace(fetch_settings=lambda: [], fetch_enabled_accounts=lambda: [])
    return SimpleNamespace(app_config=app_config, process=_Process())


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        pipeline_stream_batch_size=3,
        pipeline_stream_poll_seconds=0.01,
        pipeline_stream_progress_seconds=30.0,
    )


def _patch_runner(monkeypatch, events: list[str]) -> None:
    scoring = _Queue(list(range(7)))
    summaries = _Queue()

    def fake_score(limit: int = 500, seen_ids: set[str] | None = None) -> int:
        batch = scoring.take(limit)
        summaries.put(batch)
        events.append(f"score:{len(batch)}")
        return len(batch)

    ready = _Queue()

    def fake_summarize(limit: int = 500, seen_ids: set[str] | None = None) -> int:
        batch = summaries.take(limit)
        ready.put(batch)
        events.append(f"summarize:{len(batch)}")
        return len(batch)

    class _FakeDedup:
        def __init__(self) -> None:
            self.matches = 0

        def run_batch(self, limit: int) -> int:
            batch = ready.take(limit)
            self.matches += len(batch)
            events.append(f"dedup:{len(batch)}")
            return len(batch)

    monkeypatch.setattr(runner, "warn_legacy_config", lambda: [])
    monkeypatch.setattr(runner, "load_business_config", lambda _adapter: _FakeConfig())
    monkeypatch.setattr(runner, "get_settings", lambda: _settings())
    monkeypatch.setattr(runner, "run_score", fake_score)
    monkeypatch.setattr(runner, "run_summarize", fake_summarize)
    monkeypatch.setattr(runner, "run_crawl", lambda *, sources: events.append("crawl") or [])
    monkeypatch.setattr(runner, "StreamingDedup", _FakeDedup)


class _FakeConfig:
    crawl_sources: tuple[str, ...] = ("toutiao",)

    def snapshot(self) -> dict[str, Any]:
        return {}


def test_runner_streams_consecutive_processing_steps(monkeypatch) -> None:
    events: list[str] = []
    _patch_runner(monkeypatch, events)
    adapter = _adapter()

    result = runner.run_pipeline_once(
        ["crawl", "score", "summarize", "submission-dedup"],
        adapter=adapter,
    )

    assert result.status == "success"
    assert [step.name for step in result.steps] == [
        "crawl",
        "score",
        "summarize",
        "submission-dedup",
    ]
    assert [step["order_index"] for step in adapter.process.steps] == [1, 2, 3, 4]
    assert events[0] == "crawl"
    deduped = sum(int(event.split(":")[1]) for event in events if event.startswith("dedup:"))
    assert deduped == 7
    assert result.artifacts == {"submission_dedup_matches": "7"}
    summarized = sum(
        int(event.split(":")[1]) for event in events if event.startswith("summarize:")
    )
    assert summarized == 7
    # 小批推进：打分分多批（3+3+1），不是一次性 500 条。
    assert [e for e in events if e.startswith("score:")][:3] == ["score:3", "score:3", "score:1"]


def test_single_streamable_step_runs_serially(monkeypatch) -> None:
    events: list[str] = []
    _patch_runner(monkeypatch, events)

    runner.run_pipeline_once(["score"], adapter=_adapter())

    assert events == ["score:7"]


def test_score_stage_terminates_when_rows_never_leave_the_queue(monkeypatch) -> None:
    """回归 2026-12-14：命中排除词的稿件写回后仍被取回，打分小批原地打转。

    fetch 永远返回同样 10 条（模拟写回后仍满足取数条件），按本轮已处理 id
    去重后，第二批就没有新行，整段流水能正常收工。
    """
    from src.domain.models import PrimaryArticleForScoring
    from src.workers import score
    from tests.conftest import make_endpoint_config
    from src.business_config import business_config_context

    stuck = [
        PrimaryArticleForScoring(
            article_id=f"stuck-{index}",
            content="含排除词的稿件",
            title="",
            source=None,
            publish_time=None,
            publish_time_iso=None,
            url=None,
            keywords=[],
        )
        for index in range(10)
    ]
    fetch_calls: list[int] = []
    updates: list[dict[str, Any]] = []

    class _ProcessNamespace:
        def fetch_primary_for_scoring(self, limit: int):
            fetch_calls.append(limit)
            return stuck[:limit]

        def update_primary_scores(self, rows):
            updates.extend(rows)

    adapter = SimpleNamespace(
        process=_ProcessNamespace(),
        news_summaries=SimpleNamespace(upsert_from_primary=lambda payloads: None),
    )
    monkeypatch.setattr(score, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        score,
        "get_settings",
        lambda: SimpleNamespace(default_concurrency=1, score_promotion_threshold=60),
    )
    config = make_endpoint_config(score_exclusion_keywords=("排除词",))

    with business_config_context(config):
        seen: set[str] = set()
        outcomes = run_streaming_stages(
            [StreamStage("score", lambda n: score.run(limit=n, seen_ids=seen))],
            batch_size=10,
            poll_seconds=0.01,
        )

    assert outcomes[0].succeeded
    assert outcomes[0].progressed == 10
    assert outcomes[0].batches == 2
    # 每条只写回一次；第二批多取 10 条以越过已处理的行
    assert len(updates) == 10
    assert fetch_calls == [10, 20]


def test_take_unseen_skips_rows_stuck_at_the_queue_head() -> None:
    from src.workers import take_unseen

    seen = {"a", "b"}
    picked = take_unseen(["a", "b", "c", "d", "e"], seen, 2, key=lambda row: row)

    assert picked == ["c", "d"]
    assert seen == {"a", "b", "c", "d"}
    assert take_unseen(["a", "z"], None, 1, key=lambda row: row) == ["a", "z"]


def test_streaming_logs_only_errors_progress_and_summary(capsys) -> None:
    """并行期间只显示出错行、进度看板和收尾汇总（2026-12-14 用户反馈日志太乱）。"""
    import time

    from src.workers import ContextPropagatingThreadPoolExecutor, log_error, log_info, log_summary, worker_session

    pending = _Queue([1, 2, 3])

    def noisy(limit: int) -> int:
        with worker_session("score", limit=limit):
            batch = pending.take(limit)
            if not batch:
                log_info("score", "No primary articles pending relevance scoring.")
                log_summary("score", ok=0, failed=0)
                return 0
            # worker 内部再开线程池，安静设置也要传进去
            with ContextPropagatingThreadPoolExecutor(max_workers=2) as pool:
                pool.submit(log_info, "score", f"OK {batch[0]}: raw=40").result()
            log_error("score", f"article-{batch[0]}", RuntimeError("boom"))
            log_info("score", "WARNING something worth a look")
            log_summary("score", ok=len(batch), failed=1)
            time.sleep(0.03)
            return len(batch)

    outcomes = run_streaming_stages(
        [StreamStage("score", noisy, label="打分")],
        batch_size=1,
        poll_seconds=0.01,
        progress_seconds=0.02,
    )
    out = capsys.readouterr().out

    assert "OK 1" not in out
    assert "start" not in out
    assert "result:" not in out
    assert "No primary articles" not in out
    assert "[score] ERROR article-1: boom" in out
    assert "[score] WARNING something worth a look" in out
    assert "[进度 " in out and "打分 " in out and "出错 " in out
    assert "打分：处理 3 条，出错 3 条" in out
    assert outcomes[0].errors_logged == 3
    # 出了编排，日志恢复正常
    log_info("score", "OK after")
    assert "OK after" in capsys.readouterr().out


def test_progress_output_works_on_a_gbk_console(monkeypatch) -> None:
    """生产计划任务的控制台是 GBK：看板与汇总不能因编码报错（2026-12-14 ✓ 触发 UnicodeEncodeError）。"""
    import io
    import sys
    import time

    buffer = io.BytesIO()
    console = io.TextIOWrapper(buffer, encoding="gbk", errors="strict")
    monkeypatch.setattr(sys, "stdout", console)
    pending = _Queue([1, 2])

    def slow(limit: int) -> int:
        batch = pending.take(limit)
        time.sleep(0.03)
        return len(batch)

    import threading

    thread_errors: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))

    def lagging(limit: int) -> int:
        time.sleep(0.1)
        return 0

    outcomes = run_streaming_stages(
        [StreamStage("score", slow, label="打分"), StreamStage("summarize", lagging, label="摘要")],
        batch_size=1,
        poll_seconds=0.01,
        progress_seconds=0.02,
    )
    console.flush()
    text = buffer.getvalue().decode("gbk")

    assert all(outcome.succeeded for outcome in outcomes)
    assert "[进度 " in text
    assert thread_errors == []
    assert "打分 2 √" in text
    assert "打分：处理 2 条" in text


def test_streaming_dedup_loads_archive_once_and_checks_each_news_once(monkeypatch) -> None:
    import numpy as np

    from src.workers import submission_dedup

    news = [{"article_id": "n1"}, {"article_id": "n2"}]
    loads: list[int] = []
    compared: list[list[str]] = []

    class _Archive:
        def fetch_embeddings(self, *, lookback_days: int):
            loads.append(lookback_days)
            return [{"item_id": "i1"}]

        def fetch_news_for_dedup(self, *, limit):
            assert limit is None
            return list(news)

        def upsert_duplicate_matches(self, matches):
            return len(matches)

    adapter = SimpleNamespace(
        submission_archive=_Archive(),
        news_summaries=SimpleNamespace(update_dedup_embeddings=lambda rows: len(rows)),
    )
    monkeypatch.setattr(submission_dedup, "get_adapter", lambda: adapter)
    monkeypatch.setattr(submission_dedup, "backfill_archive_embeddings", lambda: 0)
    monkeypatch.setattr(submission_dedup, "dedup_lookback_days", lambda: 7)
    monkeypatch.setattr(submission_dedup, "dedup_recall_threshold", lambda: 0.8)
    monkeypatch.setattr(submission_dedup, "_validate_archive_vectors", lambda rows: np.zeros((1, 2)))
    monkeypatch.setattr(
        submission_dedup,
        "_prepare_news_vectors",
        lambda rows: (np.zeros((len(rows), 2)), [], len(rows)),
    )

    def fake_matches(news_rows, archive_rows, news_vectors, archive_matrix, *, threshold):
        compared.append([row["article_id"] for row in news_rows])
        return [{"article_id": row["article_id"], "item_id": "i1"} for row in news_rows]

    monkeypatch.setattr(submission_dedup, "_build_matches", fake_matches)

    dedup = submission_dedup.StreamingDedup()
    assert dedup.run_batch(1) == 1
    news.append({"article_id": "n3"})  # 上游又放出一条
    assert dedup.run_batch(10) == 2
    assert dedup.run_batch(10) == 0

    assert compared == [["n1"], ["n2", "n3"]]
    assert loads == [7]
    assert dedup.matches == 3


def test_human_summary_lists_only_failed_steps(capsys) -> None:
    from datetime import datetime, timezone

    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    result = runner.PipelineRunResult(run_id="abc", started_at=now, finished_at=now, status="partial")
    result.steps = [
        runner.StepResult("crawl", "success", now, now),
        runner.StepResult("score", "failed", now, now, error="Traceback\nRuntimeError: boom"),
    ]
    result.artifacts = {"submission_dedup_matches": "48"}

    runner._print_human_summary(result)
    out = capsys.readouterr().out

    assert "run_id: abc" in out and "finished_at:" in out
    assert "step crawl" not in out
    assert "artifact" not in out
    assert "step score: failed" in out
    assert "RuntimeError: boom" in out
