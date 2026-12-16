from __future__ import annotations

from collections.abc import Callable
from datetime import date
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.console import submission_archive_routes, submission_archive_service
from src.console.app import create_app
from src.console.auth_service import ConsoleUser
from src.console.security import require_console_user
from src.console.submission_archive_export import CSV_HEADERS, build_csv_bytes
from src.console.submission_archive_schemas import (
    CreateSubmissionReportRequest,
)


def _admin() -> ConsoleUser:
    return ConsoleUser(
        method="test",
        user_id="admin-id",
        username="admin",
        display_name="管理员",
        role="admin",
    )


def _editor() -> ConsoleUser:
    return ConsoleUser(
        method="test",
        user_id="editor-id",
        username="editor",
        display_name="值班编辑",
        role="duty_editor",
    )


def _client(user_factory: Callable[[], ConsoleUser]) -> TestClient:
    app = create_app()
    app.dependency_overrides[require_console_user] = user_factory
    return TestClient(app)


def test_admin_can_parse_report_without_writing_database() -> None:
    response = _client(_admin).post(
        "/api/submission-archive/parse",
        json={
            "pasted_text": (
                "首都教育舆情\n总第1期\n2026年7月28日\n"
                "【舆情速览】\n一、测试条目\n正文（北京日报）"
            )
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["detected_report_type"] == "wanbao"
    assert payload["items"][0]["source"] == "北京日报"


def test_duty_editor_cannot_use_report_import_api() -> None:
    response = _client(_editor).post(
        "/api/submission-archive/parse",
        json={"pasted_text": "任意文本"},
    )

    assert response.status_code == 403


def test_admin_can_export_with_repeated_report_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    csv_content = build_csv_bytes([])

    def fake_export_items(**kwargs: object) -> tuple[bytes, str]:
        captured.update(kwargs)
        return (
            csv_content,
            'attachment; filename="submission_archive_20260101-20260331.csv"; '
            "filename*=UTF-8''%E6%8A%A5%E9%80%81%E5%AD%98%E6%A1%A3_20260101-20260331.csv",
        )

    monkeypatch.setattr(
        submission_archive_service,
        "export_items",
        fake_export_items,
    )

    response = _client(_admin).get(
        "/api/submission-archive/export",
        params=[
            ("date_from", "2026-01-01"),
            ("date_to", "2026-03-31"),
            ("report_types", "zongbao"),
            ("report_types", "wanbao"),
        ],
    )

    assert response.status_code == 200
    assert response.content == csv_content
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    disposition = response.headers["content-disposition"]
    assert 'filename="submission_archive_20260101-20260331.csv"' in disposition
    assert "filename*=UTF-8''" in disposition
    assert captured == {
        "date_from": date(2026, 1, 1),
        "date_to": date(2026, 3, 31),
        "report_types": ["zongbao", "wanbao"],
    }


def test_export_end_to_end_encodes_chinese_filename_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real service, filename builder, and response header path."""

    class _SubmissionArchiveNamespace:
        def fetch_export_rows(
            self,
            **_kwargs: object,
        ) -> list[dict[str, object]]:
            return [
                {
                    "report_type": "zongbao",
                    "report_date": date(2026, 1, 2),
                    "compiled_date": date(2026, 1, 1),
                    "issue_no": "总第1期",
                    "order_index": 1,
                    "section": "重点关注",
                    "title": "测试标题",
                    "body": "测试正文",
                    "source": "测试来源",
                    "urls": ["https://example.com/article"],
                }
            ]

        def count_export_rows(self, **_kwargs: object) -> tuple[int, int]:
            return 1, 1

    class _Adapter:
        submission_archive = _SubmissionArchiveNamespace()

    monkeypatch.setattr(
        submission_archive_service,
        "get_adapter",
        lambda: _Adapter(),
    )

    response = _client(_admin).get(
        "/api/submission-archive/export"
        "?date_from=2026-01-01&date_to=2026-03-31"
    )

    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert "filename*=UTF-8''%E6%8A%A5%E9%80%81%E5%AD%98%E6%A1%A3" in disposition
    assert "20260101-20260331" in disposition
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert "测试标题" in response.content.decode("utf-8-sig")


def test_empty_export_returns_header_only_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        submission_archive_service,
        "export_items",
        lambda **_kwargs: (
            build_csv_bytes([]),
            'attachment; filename="submission_archive_all.csv"; '
            "filename*=UTF-8''%E6%8A%A5%E9%80%81%E5%AD%98%E6%A1%A3_%E5%85%A8%E9%83%A8.csv",
        ),
    )

    response = _client(_admin).get("/api/submission-archive/export")

    assert response.status_code == 200
    decoded = response.content.decode("utf-8-sig")
    assert decoded == ",".join(CSV_HEADERS) + "\r\n"


@pytest.mark.parametrize(
    "path",
    [
        "/api/submission-archive/export",
        "/api/submission-archive/export/preview",
    ],
)
def test_duty_editor_cannot_use_export_apis(path: str) -> None:
    response = _client(_editor).get(path)

    assert response.status_code == 403


@pytest.mark.parametrize(
    "query",
    [
        "date_from=2026-04-01&date_to=2026-03-31",
        "report_types=invalid",
    ],
)
def test_export_rejects_invalid_filters(query: str) -> None:
    response = _client(_admin).get(f"/api/submission-archive/export?{query}")

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")


def test_export_above_row_limit_returns_json_error_without_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_export_items(**_kwargs: object) -> tuple[bytes, str]:
        raise ValueError("导出条目超过 50000 行，请收窄日期范围后重试")

    monkeypatch.setattr(
        submission_archive_service,
        "export_items",
        fake_export_items,
    )

    response = _client(_admin).get("/api/submission-archive/export")

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")
    assert "text/csv" not in response.headers["content-type"]
    assert "请收窄日期范围" in response.json()["detail"]


def test_export_preview_returns_counts_and_backend_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_preview_export(**kwargs: object) -> dict[str, int]:
        captured.update(kwargs)
        return {"report_count": 42, "item_count": 517, "max_rows": 50_000}

    monkeypatch.setattr(
        submission_archive_service,
        "preview_export",
        fake_preview_export,
    )

    response = _client(_admin).get(
        "/api/submission-archive/export/preview",
        params=[("report_types", "feedback")],
    )

    assert response.status_code == 200
    assert response.json() == {
        "report_count": 42,
        "item_count": 517,
        "max_rows": 50_000,
    }
    assert captured == {
        "date_from": None,
        "date_to": None,
        "report_types": ["feedback"],
    }


def test_create_report_api_returns_before_link_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched_report_ids: list[str] = []

    def fake_create_report(**_kwargs: object) -> dict[str, object]:
        return {
            "report": {"id": "report-id", "items": []},
            "link_summary": {"processing": 1},
        }

    monkeypatch.setattr(
        submission_archive_service,
        "create_report",
        fake_create_report,
    )
    monkeypatch.setattr(
        submission_archive_routes,
        "launch_submission_report_processing",
        launched_report_ids.append,
    )
    request = CreateSubmissionReportRequest(
        report_type="zongbao",
        report_date=date(2026, 7, 29),
        compiled_date=date(2026, 7, 29),
        pasted_text="原始全文",
        items=[{"title": "测试条目"}],
    )

    result = submission_archive_routes.create_report_api(
        request,
        _admin(),
    )

    assert result["report"]["id"] == "report-id"
    assert launched_report_ids == ["report-id"]


def test_create_report_conflict_serializes_database_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_id = UUID("f4054ecc-f97a-443c-bd41-90b0a9f8edbb")

    def fake_create_report(**_kwargs: object) -> dict[str, object]:
        raise submission_archive_service.SubmissionReportConflictError(
            {
                "id": report_id,
                "report_type": "wanbao",
                "report_date": date(2026, 7, 23),
                "title_line": "首都教育舆情",
                "item_count": 12,
            }
        )

    monkeypatch.setattr(
        submission_archive_service,
        "create_report",
        fake_create_report,
    )

    response = _client(_admin).post(
        "/api/submission-archive/reports",
        json={
            "report_type": "wanbao",
            "report_date": "2026-07-23",
            "compiled_date": "2026-07-23",
            "pasted_text": "原始全文",
            "items": [{"title": "测试条目"}],
        },
    )

    assert response.status_code == 409
    existing = response.json()["detail"]["existing_report"]
    assert existing["id"] == str(report_id)
    assert existing["report_date"] == "2026-07-23"
    assert existing["item_count"] == 12


def test_get_report_api_returns_prior_match_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        submission_archive_service,
        "get_report",
        lambda report_id: {
            "id": report_id,
            "report_type": "feedback",
            "prior_match_pending": True,
            "items": [],
        },
    )

    response = _client(_editor).get(
        "/api/submission-archive/reports/report-1"
    )

    assert response.status_code == 200
    assert response.json()["prior_match_pending"] is True


def test_link_queue_api_passes_optional_report_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    pending_item = {
        "id": "item-1",
        "report_id": "report-1",
        "candidate_title": "系统候选标题",
        "candidate_body": "系统候选正文",
        "candidate_source": "北京日报",
        "candidate_url": "https://example.com/article-1",
        "report_type": "zongbao",
        "report_date": "2026-09-05",
    }

    def fake_list_pending_links(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {
            "items": [pending_item],
            "total": 1,
            "limit": 1,
            "offset": 0,
        }

    monkeypatch.setattr(
        submission_archive_service,
        "list_pending_links",
        fake_list_pending_links,
    )

    response = _client(_editor).get(
        "/api/submission-archive/link-queue",
        params={"report_id": "report-1", "limit": 1, "offset": 0},
    )

    assert response.status_code == 200
    assert captured == {
        "limit": 1,
        "offset": 0,
        "report_id": "report-1",
    }
    assert response.json()["items"] == [pending_item]


def test_link_queue_api_omits_report_filter_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_list_pending_links(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"items": [], "total": 0, "limit": 50, "offset": 0}

    monkeypatch.setattr(
        submission_archive_service,
        "list_pending_links",
        fake_list_pending_links,
    )

    response = _client(_editor).get("/api/submission-archive/link-queue")

    assert response.status_code == 200
    assert response.json() == {
        "items": [],
        "total": 0,
        "limit": 50,
        "offset": 0,
    }
    assert captured == {"limit": 50, "offset": 0, "report_id": None}


def test_link_candidates_api_uses_contract_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_search_link_candidates(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {
            "item": {"id": "item-1"},
            "items": [],
            "window_days": 15,
            "window_start": date(2026, 7, 25),
            "window_end": date(2026, 8, 24),
            "has_more": False,
        }

    monkeypatch.setattr(
        submission_archive_service,
        "search_link_candidates",
        fake_search_link_candidates,
    )

    response = _client(_editor).get(
        "/api/submission-archive/items/item-1/link-candidates",
        params={"q": "招生"},
    )

    assert response.status_code == 200
    assert captured == {
        "item_id": "item-1",
        "query": "招生",
        "window_days": 15,
        "limit": 20,
        "offset": 0,
    }
    assert response.json()["window_start"] == "2026-07-25"
    assert "total" not in response.json()


def test_link_candidates_api_rejects_blank_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        submission_archive_service,
        "search_link_candidates",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("q 不能为空")),
    )

    response = _client(_editor).get(
        "/api/submission-archive/items/item-1/link-candidates",
        params={"q": "   "},
    )

    assert response.status_code == 422


def test_link_candidates_api_rejects_more_than_ten_terms() -> None:
    # 走真实 service：切词在调用 adapter 之前完成，超限直接 422（不触库）
    response = _client(_editor).get(
        "/api/submission-archive/items/item-1/link-candidates",
        params={"q": " ".join(f"term{index}" for index in range(11))},
    )

    assert response.status_code == 422
    assert "10" in response.json()["detail"]


def test_manual_link_and_unlink_routes_return_updated_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = {"article_id": "article-1", "link_status": "matched"}
    unlinked = {"article_id": None, "link_status": "unmatched"}
    monkeypatch.setattr(
        submission_archive_service,
        "manual_link_item",
        lambda **_kwargs: linked,
    )
    monkeypatch.setattr(
        submission_archive_service,
        "manual_unlink_item",
        lambda **_kwargs: unlinked,
    )
    client = _client(_editor)

    link_response = client.post(
        "/api/submission-archive/items/item-1/manual-link",
        json={"article_id": "article-1"},
    )
    unlink_response = client.delete(
        "/api/submission-archive/items/item-1/manual-link"
    )

    assert link_response.status_code == 200
    assert link_response.json() == linked
    assert unlink_response.status_code == 200
    assert unlink_response.json() == unlinked


def test_manual_link_processing_conflict_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_processing(**_kwargs: object) -> dict[str, object]:
        raise submission_archive_service.SubmissionLinkProcessingError(
            "正在处理"
        )

    monkeypatch.setattr(
        submission_archive_service,
        "manual_link_item",
        raise_processing,
    )

    response = _client(_editor).post(
        "/api/submission-archive/items/item-1/manual-link",
        json={"article_id": "article-1"},
    )

    assert response.status_code == 409


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (
            submission_archive_service.SubmissionReportNotFoundError(
                "未找到这个存档条目"
            ),
            404,
        ),
        (ValueError("article_id 在 news_summaries 中不存在"), 422),
    ],
)
def test_manual_link_maps_not_found_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_status: int,
) -> None:
    def raise_error(**_kwargs: object) -> dict[str, object]:
        raise error

    monkeypatch.setattr(
        submission_archive_service,
        "manual_link_item",
        raise_error,
    )

    response = _client(_editor).post(
        "/api/submission-archive/items/item-1/manual-link",
        json={"article_id": "article-1"},
    )

    assert response.status_code == expected_status


def test_fetch_duplicate_details_accepts_article_id_with_slashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    article_id = "chinanews:/ty/2026/08-05/10672568"

    def fake_fetch_duplicate_details(value: str) -> dict[str, object]:
        captured["article_id"] = value
        return {"matches": [{"title": "条目", "body": "报送稿正文"}]}

    monkeypatch.setattr(
        submission_archive_service,
        "fetch_duplicate_details",
        fake_fetch_duplicate_details,
    )

    response = _client(_editor).get(
        "/api/submission-archive/duplicates/"
        "chinanews%3A%2Fty%2F2026%2F08-05%2F10672568"
    )

    assert response.status_code == 200
    assert response.json() == {"matches": [{"title": "条目", "body": "报送稿正文"}]}
    assert captured["article_id"] == article_id


def test_fetch_prior_item_match_details_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {
        "matches": [
            {
                "prior_item_id": "22222222-2222-2222-2222-222222222222",
                "title": "更早条目",
                "body": "报送稿正文",
                "source": "北京日报",
                "report_type": "zongbao",
                "report_date": "2026-08-31",
                "issue_no": "第10期",
                "similarity": 1.0,
                "match_method": "article",
            }
        ]
    }
    monkeypatch.setattr(
        submission_archive_service,
        "fetch_prior_item_match_details",
        lambda item_id: expected if item_id == "item-1" else {"matches": []},
    )

    response = _client(_editor).get(
        "/api/submission-archive/items/item-1/prior-matches"
    )

    assert response.status_code == 200
    assert response.json() == expected


def test_decide_prior_match_route_returns_refreshed_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    expected = {
        "item_id": "item-1",
        "prior_match": {
            "status": "submitted",
            "decidable": True,
            "decision": "submitted",
            "top_similarity": 0.87,
            "count": 2,
        },
        "link": None,
    }

    def fake_decide_prior_match(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(
        submission_archive_service,
        "decide_prior_match",
        fake_decide_prior_match,
    )

    response = _client(_editor).post(
        "/api/submission-archive/items/item-1/prior-match-decision",
        json={"decision": "submitted"},
    )

    assert response.status_code == 200
    assert response.json() == expected
    assert captured == {
        "item_id": "item-1",
        "decision": "submitted",
        "user": _editor(),
    }


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (
            submission_archive_service.SubmissionReportNotFoundError(
                "未找到这个存档条目"
            ),
            404,
        ),
        (ValueError("该条目当前不可判定"), 422),
    ],
)
def test_decide_prior_match_route_maps_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_status: int,
) -> None:
    def raise_error(**_kwargs: object) -> dict[str, object]:
        raise error

    monkeypatch.setattr(
        submission_archive_service,
        "decide_prior_match",
        raise_error,
    )

    response = _client(_editor).post(
        "/api/submission-archive/items/item-1/prior-match-decision",
        json={"decision": "not_submitted"},
    )

    assert response.status_code == expected_status


def test_decide_prior_match_route_requires_authentication() -> None:
    async def unauthenticated() -> ConsoleUser:
        raise HTTPException(status_code=401, detail="Not authenticated")

    app = create_app()
    app.dependency_overrides[require_console_user] = unauthenticated
    response = TestClient(app).post(
        "/api/submission-archive/items/item-1/prior-match-decision",
        json={"decision": None},
    )

    assert response.status_code == 401


def test_dismiss_duplicates_accepts_article_id_with_slashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    article_id = "chinanews:/ty/2026/08-05/10672568"

    def fake_dismiss_duplicates(**kwargs: object) -> int:
        captured.update(kwargs)
        return 1

    monkeypatch.setattr(
        submission_archive_service,
        "dismiss_duplicates",
        fake_dismiss_duplicates,
    )

    response = _client(_editor).post(
        "/api/submission-archive/duplicates/"
        "chinanews%3A%2Fty%2F2026%2F08-05%2F10672568/dismiss"
    )

    assert response.status_code == 200
    assert response.json() == {"dismissed": 1}
    assert captured["article_id"] == article_id
    assert captured["user"] == _editor()


def test_update_item_route_returns_updated_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    updated = {"id": "item-1", "title": "新标题", "source": "北京日报"}

    def fake_update_item_fields(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return updated

    monkeypatch.setattr(
        submission_archive_service,
        "update_item_fields",
        fake_update_item_fields,
    )

    response = _client(_admin).patch(
        "/api/submission-archive/items/item-1",
        json={
            "title": "新标题",
            "body": "新正文",
            "source": "北京日报",
            "urls": ["https://example.com/a"],
        },
    )

    assert response.status_code == 200
    assert response.json() == updated
    assert captured == {
        "item_id": "item-1",
        "title": "新标题",
        "body": "新正文",
        "source": "北京日报",
        "urls": ["https://example.com/a"],
    }


def test_duty_editor_cannot_update_item() -> None:
    response = _client(_editor).patch(
        "/api/submission-archive/items/item-1",
        json={"title": "新标题"},
    )

    assert response.status_code == 403


class _SearchArchiveNamespace:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    def search_report_items(self, **kwargs: object) -> list[dict[str, object]]:
        self.kwargs = kwargs
        return [{"id": "item-1", "title": "双减政策落地"}]


class _SearchArchiveAdapter:
    def __init__(self) -> None:
        self.submission_archive = _SearchArchiveNamespace()


def test_search_archive_route_echoes_terms_to_frontend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _SearchArchiveAdapter()
    monkeypatch.setattr(submission_archive_service, "get_adapter", lambda: adapter)

    response = _client(_editor).get(
        "/api/submission-archive/search",
        params={"q": "双减　课后 双减"},
    )

    assert response.status_code == 200
    assert adapter.submission_archive.kwargs["terms"] == ["双减", "课后"]
    payload = response.json()
    assert payload["terms"] == ["双减", "课后"]
    assert payload["total"] == 1


def test_search_archive_route_rejects_more_than_ten_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_get_adapter() -> None:
        raise AssertionError("over-limit searches must not reach the database adapter")

    monkeypatch.setattr(submission_archive_service, "get_adapter", fail_get_adapter)

    response = _client(_editor).get(
        "/api/submission-archive/search",
        params={"q": " ".join(f"词{i}" for i in range(11))},
    )

    assert response.status_code == 422
    assert "检索词最多" in response.json()["detail"]
