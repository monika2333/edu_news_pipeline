"""汇总审阅「入库日期」筛选：/review 的 created_on 参数按新闻入库日期过滤。"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi.testclient import TestClient

from src.adapters.db_postgres_manual_reviews._base import (
    CREATED_LOCAL_DATE_EXPRESSION,
    _build_manual_review_filters,
)
from src.console import manual_filter_query_service, manual_filter_service
from src.console.app import create_app
from src.console.security import ConsoleUser, require_console_user


def test_review_filters_add_created_on_clause_with_shanghai_date() -> None:
    clauses, params = _build_manual_review_filters(
        owner_user_id="admin-1",
        status="backup",
        report_type="zongbao",
        created_on=date(2026, 12, 19),
    )
    assert clauses[-1] == f"{CREATED_LOCAL_DATE_EXPRESSION} = %s"
    assert "Asia/Shanghai" in CREATED_LOCAL_DATE_EXPRESSION
    assert params[-1] == date(2026, 12, 19)


def test_review_filters_without_created_on_have_no_date_clause() -> None:
    clauses, params = _build_manual_review_filters(
        owner_user_id="admin-1",
        status="backup",
        report_type="zongbao",
    )
    assert all(CREATED_LOCAL_DATE_EXPRESSION not in clause for clause in clauses)
    assert date(2026, 12, 19) not in params


class _CapturingNamespace:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def fetch(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        self.calls.append(kwargs)
        return [], 0


class _NoBadges:
    def fetch_duplicate_badges(self, article_ids: Any) -> dict[str, Any]:
        del article_ids
        return {}


class _CapturingAdapter:
    def __init__(self) -> None:
        self.manual_reviews = _CapturingNamespace()
        self.submission_archive = _NoBadges()


def test_list_review_passes_created_on_to_adapter(monkeypatch) -> None:
    adapter = _CapturingAdapter()
    monkeypatch.setattr(manual_filter_query_service, "get_adapter", lambda: adapter)
    manual_filter_service.list_review(
        "backup",
        owner_user_id="admin-1",
        limit=200,
        report_type="zongbao",
        created_on=date(2026, 12, 19),
    )
    manual_filter_service.list_review(
        "backup",
        owner_user_id="admin-1",
        limit=200,
        report_type="zongbao",
    )
    assert adapter.manual_reviews.calls[0]["created_on"] == date(2026, 12, 19)
    assert "created_on" not in adapter.manual_reviews.calls[1]


def test_review_route_parses_created_on(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_list_review(decision: str, **kwargs: Any) -> dict[str, Any]:
        captured["decision"] = decision
        captured.update(kwargs)
        return {"items": [], "total": 0}

    monkeypatch.setattr(manual_filter_service, "list_review", fake_list_review)
    app = create_app()
    app.dependency_overrides[require_console_user] = lambda: ConsoleUser(
        method="test",
        user_id="admin-id",
        username="admin",
        display_name="测试管理员",
        role="admin",
    )
    client = TestClient(app)
    ok = client.get(
        "/api/manual_filter/review",
        params={"decision": "backup", "report_type": "zongbao", "created_on": "2026-12-19"},
    )
    assert ok.status_code == 200, ok.text
    assert captured["created_on"] == date(2026, 12, 19)
    bad = client.get(
        "/api/manual_filter/review",
        params={"decision": "backup", "created_on": "not-a-date"},
    )
    assert bad.status_code == 422
