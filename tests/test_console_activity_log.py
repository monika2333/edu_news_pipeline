from __future__ import annotations

import logging

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.console import activity_log, security
from src.console.activity_log import LOGGER_NAME, ActivityLogMiddleware, describe_request
from src.console.auth_service import SESSION_COOKIE_NAME, ConsoleUser


# ------------------------------------------------------------ describe_request


def test_polling_get_requests_are_hidden() -> None:
    for path in (
        "/api/manual_filter/candidates",
        "/api/manual_filter/stats",
        "/api/articles/ingest-status",
        "/static/js/app.js",
    ):
        assert describe_request("GET", path, 200) is None


def test_get_server_error_is_shown() -> None:
    text = describe_request("GET", "/api/manual_filter/stats", 500)
    assert text == "出错：GET /api/manual_filter/stats（状态 500）"


def test_get_client_error_stays_hidden() -> None:
    # 登录过期后页面轮询会连续 401，不能刷屏
    assert describe_request("GET", "/api/manual_filter/stats", 401) is None


def test_page_open_is_shown() -> None:
    assert describe_request("GET", "/manual_filter", 200) == "打开全量新闻筛选页"
    assert describe_request("GET", "/submission-archive/abc", 200) == "打开报送存档页"
    assert describe_request("GET", "/manual_filter", 303) is None


def test_decide_lists_each_decision_with_count() -> None:
    text = describe_request(
        "POST",
        "/api/manual_filter/decide",
        200,
        {"selected_ids": ["771"], "discarded_ids": ["1", "2"], "report_type": "wanbao"},
    )
    assert text == "采纳 1 条 771、放弃 2 条（晚报）"


def test_duty_decide_is_prefixed() -> None:
    text = describe_request(
        "POST",
        "/api/duty/shifts/s1/decide",
        200,
        {"backup_ids": ["9"], "report_type": "zongbao"},
    )
    assert text == "值班：备选 1 条 9（综报）"


def test_duty_single_review_update() -> None:
    text = describe_request(
        "PUT",
        "/api/duty/shifts/s1/reviews/abc:1",
        200,
        {"decision": "discarded"},
    )
    assert text == "值班：放弃 abc:1"


def test_cleanup_candidates_preview_and_real() -> None:
    body = {
        "created_before": "2026-12-01",
        "buckets": [
            {"region": "internal", "sentiment": "positive"},
            {"region": "external", "sentiment": "negative"},
        ],
        "dry_run": True,
    }
    preview = describe_request("POST", "/api/manual_filter/cleanup-candidates", 200, body)
    assert preview == "预览清理旧候选新闻 京内正面、京外负面（2026-12-01 之前）"
    real = describe_request(
        "POST", "/api/manual_filter/cleanup-candidates", 200, {**body, "dry_run": False}
    )
    assert real == "清理旧候选新闻 京内正面、京外负面（2026-12-01 之前）"


def test_login_shows_account_but_never_password() -> None:
    text = describe_request(
        "POST", "/api/auth/login", 200, {"username": "zhang", "password": "secret"}
    )
    assert text == "登录（账号 zhang）"
    assert "secret" not in text


def test_failed_write_is_marked() -> None:
    text = describe_request("POST", "/api/manual_filter/order", 409, {})
    assert text == "调整排序 —— 失败（状态 409）"


def test_unknown_write_falls_back_to_path() -> None:
    assert describe_request("POST", "/api/something/new", 200) == "调用 POST /api/something/new"


def test_method_must_match() -> None:
    # 同一路径不同方法是不同操作
    assert describe_request("DELETE", "/api/admin/crawl-accounts/7", 200) == "删除抓取账号 7"
    assert describe_request("PATCH", "/api/admin/crawl-accounts/7", 200) == "修改抓取账号 7"


def test_bad_body_shape_does_not_raise() -> None:
    text = describe_request(
        "POST", "/api/manual_filter/cleanup-candidates", 200, {"buckets": "oops"}
    )
    assert text is not None


# ------------------------------------------------------------ middleware


@pytest.fixture
def captured(caplog: pytest.LogCaptureFixture):
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    yield caplog
    logger.removeHandler(caplog.handler)


def _build_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    user = ConsoleUser(
        method="session",
        username="zhang",
        display_name="张三",
        role="admin",
    )
    monkeypatch.setattr(
        security, "resolve_session", lambda raw: user if raw == "good" else None
    )
    app = FastAPI()
    app.add_middleware(ActivityLogMiddleware)

    @app.post("/api/manual_filter/decide")
    def decide(
        payload: dict,
        current: ConsoleUser = Depends(security.require_console_user),
    ) -> dict:
        return {"ok": True, "user": current.username}

    @app.get("/api/manual_filter/stats")
    def stats(current: ConsoleUser = Depends(security.require_console_user)) -> dict:
        return {"n": 1}

    @app.post("/api/manual_filter/order")
    def order() -> dict:
        raise HTTPException(status_code=409, detail="conflict")

    return app


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]


def test_middleware_logs_actor_and_action(monkeypatch, captured) -> None:
    client = TestClient(_build_app(monkeypatch))
    client.cookies.set(SESSION_COOKIE_NAME, "good")
    resp = client.post(
        "/api/manual_filter/decide",
        json={"selected_ids": ["771"], "report_type": "zongbao"},
    )
    # 中间件读了请求体，接口仍然拿得到完整请求体
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "user": "zhang"}
    assert _messages(captured) == ["张三  采纳 1 条 771（综报）"]


def test_middleware_hides_polling(monkeypatch, captured) -> None:
    client = TestClient(_build_app(monkeypatch))
    client.cookies.set(SESSION_COOKIE_NAME, "good")
    assert client.get("/api/manual_filter/stats").status_code == 200
    assert _messages(captured) == []


def test_middleware_logs_failure_without_user(monkeypatch, captured) -> None:
    client = TestClient(_build_app(monkeypatch))
    assert client.post("/api/manual_filter/order").status_code == 409
    assert _messages(captured) == ["未登录  调整排序 —— 失败（状态 409）"]


def test_logger_failure_never_breaks_request(monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("log broken")

    monkeypatch.setattr(activity_log, "describe_request", boom)
    client = TestClient(_build_app(monkeypatch))
    client.cookies.set(SESSION_COOKIE_NAME, "good")
    resp = client.post("/api/manual_filter/decide", json={})
    assert resp.status_code == 200


def test_console_app_installs_middleware() -> None:
    from src.console.app import create_app

    app = create_app()
    assert any(m.cls is ActivityLogMiddleware for m in app.user_middleware)
