from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional, Sequence

from src.workers import crawl_sources


class _Ingest:
    def __init__(self, *, missing_ids: set[str], pending_ids: Optional[set[str]] = None) -> None:
        self.missing_ids = missing_ids
        self.pending_ids = pending_ids or set()
        self.pending_windows: list[float] = []
        self.feed_rows: list[dict[str, Any]] = []
        self.detail_rows: list[dict[str, Any]] = []
        self.filtered_rows: list[dict[str, Any]] = []
        self.missing_queries = 0

    @staticmethod
    def get_existing_raw_ids() -> set[str]:
        return {"already-listed"}

    def get_recent_raw_ids_pending_detail(self, within_hours: float) -> set[str]:
        self.pending_windows.append(within_hours)
        return set(self.pending_ids)

    def upsert_raw_feed_rows(self, rows: Sequence[dict[str, Any]]) -> int:
        self.feed_rows = list(rows)
        return len(rows)

    def get_raw_ids_missing_content(self, article_ids: Sequence[str]) -> set[str]:
        self.missing_queries += 1
        return set(article_ids) & self.missing_ids

    def update_raw_details(self, rows: Sequence[dict[str, Any]]) -> int:
        self.detail_rows = list(rows)
        return len(rows)

    def upsert_filtered(self, rows: Sequence[dict[str, Any]]) -> int:
        self.filtered_rows = list(rows)
        return len(rows)


class _Adapter:
    def __init__(self, *, missing_ids: set[str], pending_ids: Optional[set[str]] = None) -> None:
        self.ingest = _Ingest(missing_ids=missing_ids, pending_ids=pending_ids)


def _prepare_feed(item: str, _fetched_at: datetime) -> tuple[str, dict[str, Any]]:
    return item, {"article_id": item, "title": item, "source": "test"}


def _detail_row(item: str, article_id: str, fetched_at: datetime) -> dict[str, Any]:
    return {
        "article_id": article_id,
        "title": item,
        "source": "test",
        "content_markdown": f"education detail for {item}",
        "detail_fetched_at": fetched_at,
    }


def test_shared_flow_fetches_only_missing_content_and_counts_duplicates() -> None:
    adapter = _Adapter(missing_ids={"first"})
    received_existing_ids: set[str] = set()

    def list_items(_limit: Optional[int], existing_ids: set[str]) -> list[str]:
        received_existing_ids.update(existing_ids)
        return ["first", "second", "first"]

    stats = crawl_sources._run_source_flow(
        adapter=adapter,
        flow=crawl_sources.SourceFlow(
            source="test",
            display_name="Test",
            list_items=list_items,
            prepare_feed=_prepare_feed,
            fetch_detail=_detail_row,
        ),
        keywords=["education"],
        remaining_limit=10,
    )

    assert received_existing_ids == {"already-listed"}
    assert stats == {"consumed": 2, "ok": 1, "failed": 0, "skipped": 2}
    assert [row["article_id"] for row in adapter.ingest.feed_rows] == ["first", "second"]
    assert [row["article_id"] for row in adapter.ingest.detail_rows] == ["first"]
    assert [row["article_id"] for row in adapter.ingest.filtered_rows] == ["first"]


def test_recent_failed_detail_is_listed_again_and_retried(monkeypatch) -> None:
    """详情失败的稿已在库里，但近期没抓成功：不算已存在，下一轮重新列出并补抓。"""

    class _PendingIngest(_Ingest):
        @staticmethod
        def get_existing_raw_ids() -> set[str]:
            return {"already-listed", "failed-recently"}

    adapter = _Adapter(missing_ids={"failed-recently"})
    adapter.ingest = _PendingIngest(missing_ids={"failed-recently"}, pending_ids={"failed-recently"})
    received_existing_ids: set[str] = set()

    def list_items(_limit: Optional[int], existing_ids: set[str]) -> list[str]:
        received_existing_ids.update(existing_ids)
        return [item for item in ["failed-recently", "already-listed"] if item not in existing_ids]

    stats = crawl_sources._run_source_flow(
        adapter=adapter,
        flow=crawl_sources.SourceFlow(
            source="test",
            display_name="Test",
            list_items=list_items,
            prepare_feed=_prepare_feed,
            fetch_detail=_detail_row,
        ),
        keywords=["education"],
        remaining_limit=10,
    )

    assert received_existing_ids == {"already-listed"}
    assert adapter.ingest.pending_windows == [crawl_sources.DETAIL_RETRY_WINDOW_HOURS]
    assert [row["article_id"] for row in adapter.ingest.detail_rows] == ["failed-recently"]
    assert stats["ok"] == 1


def test_pending_detail_query_failure_keeps_full_existing_ids(monkeypatch) -> None:
    errors: list[str] = []
    monkeypatch.setattr(
        crawl_sources,
        "log_error",
        lambda _worker, context, _exc: errors.append(context),
    )

    class _BrokenPendingIngest(_Ingest):
        def get_recent_raw_ids_pending_detail(self, within_hours: float) -> set[str]:
            raise RuntimeError("db down")

    adapter = _Adapter(missing_ids=set())
    adapter.ingest = _BrokenPendingIngest(missing_ids=set())
    received_existing_ids: set[str] = set()

    def list_items(_limit: Optional[int], existing_ids: set[str]) -> list[str]:
        received_existing_ids.update(existing_ids)
        return []

    crawl_sources._run_source_flow(
        adapter=adapter,
        flow=crawl_sources.SourceFlow(
            source="test",
            display_name="Test",
            list_items=list_items,
            prepare_feed=_prepare_feed,
            fetch_detail=_detail_row,
        ),
        keywords=[],
        remaining_limit=10,
    )

    assert received_existing_ids == {"already-listed"}
    assert errors == ["test_pending_detail_ids"]


def test_shared_flow_accepts_details_from_list_without_missing_query() -> None:
    adapter = _Adapter(missing_ids=set())
    flow = crawl_sources.SourceFlow(
        source="embedded",
        display_name="Embedded",
        list_items=lambda _limit, _existing: ["article"],
        prepare_feed=_prepare_feed,
        fetch_detail=_detail_row,
        details_in_list=True,
    )

    stats = crawl_sources._run_source_flow(
        adapter=adapter,
        flow=flow,
        keywords=[],
        remaining_limit=None,
    )

    assert stats == {"consumed": 1, "ok": 1, "failed": 0, "skipped": 0}
    assert adapter.ingest.missing_queries == 0
    assert [row["article_id"] for row in adapter.ingest.detail_rows] == ["article"]


def test_run_dispatches_source_alias_through_registry(monkeypatch) -> None:
    calls: list[Optional[int]] = []

    @contextmanager
    def worker_session(*_args: Any, **_kwargs: Any):
        yield

    def run_tencent_flow(**kwargs: Any) -> crawl_sources.CrawlStats:
        calls.append(kwargs["remaining_limit"])
        return {"consumed": 1, "ok": 1, "failed": 0, "skipped": 0}

    monkeypatch.setattr(
        crawl_sources,
        "get_settings",
        lambda: SimpleNamespace(process_limit=None),
    )
    monkeypatch.setattr(
        crawl_sources,
        "get_adapter",
        lambda: SimpleNamespace(
            ingest=SimpleNamespace(get_seen_raw_tokens=lambda: set())
        ),
    )
    monkeypatch.setattr(
        crawl_sources,
        "get_business_config",
        lambda: SimpleNamespace(crawl_sources=("toutiao",), accounts={}, education_keywords=()),
    )
    monkeypatch.setattr(crawl_sources, "worker_session", worker_session)
    monkeypatch.setattr(crawl_sources, "_run_tencent_flow", run_tencent_flow)

    crawl_sources.run(limit=2, sources=["qq"])

    assert calls == [2]


def test_toutiao_without_enabled_authors_logs_and_returns_empty_stats(
    monkeypatch,
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(
        crawl_sources,
        "log_info",
        lambda _worker, message: messages.append(message),
    )

    stats = crawl_sources._run_toutiao_flow(
        adapter=_Adapter(missing_ids=set()),
        accounts=[],
        show_browser=False,
        timeout_value=15,
        lang="zh-CN",
        keywords=[],
        remaining_limit=10,
        seen_tokens=set(),
        first_run_limit=10,
    )

    assert stats == {"consumed": 0, "ok": 0, "failed": 0, "skipped": 0}
    assert "Toutiao has no enabled accounts; skipped." in messages


def test_m20_run_isolates_source_exception_with_traceback_and_failure_count(
    monkeypatch,
) -> None:
    calls: list[str] = []
    errors: list[tuple[str, str]] = []
    messages: list[str] = []
    summaries: list[dict[str, Any]] = []

    @contextmanager
    def worker_session(*_args: Any, **_kwargs: Any):
        yield

    def run_toutiao_flow(**_kwargs: Any) -> crawl_sources.CrawlStats:
        calls.append("toutiao")
        raise RuntimeError("broken source")

    def run_tencent_flow(**_kwargs: Any) -> crawl_sources.CrawlStats:
        calls.append("tencent")
        return {"consumed": 1, "ok": 1, "failed": 0, "skipped": 0}

    monkeypatch.setattr(
        crawl_sources,
        "get_settings",
        lambda: SimpleNamespace(process_limit=None),
    )
    monkeypatch.setattr(
        crawl_sources,
        "get_adapter",
        lambda: SimpleNamespace(
            ingest=SimpleNamespace(get_seen_raw_tokens=lambda: set())
        ),
    )
    monkeypatch.setattr(
        crawl_sources,
        "get_business_config",
        lambda: SimpleNamespace(crawl_sources=("toutiao",), accounts={}, education_keywords=()),
    )
    monkeypatch.setattr(crawl_sources, "worker_session", worker_session)
    monkeypatch.setattr(crawl_sources, "_run_toutiao_flow", run_toutiao_flow)
    monkeypatch.setattr(crawl_sources, "_run_tencent_flow", run_tencent_flow)
    monkeypatch.setattr(
        crawl_sources,
        "log_error",
        lambda _worker, item, error: errors.append((item, str(error))),
    )
    monkeypatch.setattr(
        crawl_sources,
        "log_info",
        lambda _worker, message: messages.append(message),
    )
    monkeypatch.setattr(
        crawl_sources,
        "log_summary",
        lambda _worker, **kwargs: summaries.append(kwargs),
    )

    failed_sources = crawl_sources.run(limit=2, sources=["toutiao", "tencent"])

    assert calls == ["toutiao", "tencent"]
    assert errors == [("toutiao_source", "broken source")]
    assert failed_sources == ["toutiao"]
    assert summaries == [{"ok": 1, "failed": 1, "skipped": None}]
    assert any("Traceback (most recent call last)" in message for message in messages)
