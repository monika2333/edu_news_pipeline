"""汇总审阅页搜索过滤（getVisibleItems 多词 AND）浏览器端行为测试（jsdom）的 pytest 入口。

页面经真实路由渲染（模板改动会被一并覆盖），写入临时文件后交给
tests/js/duty_summary_search.test.js 运行，夹具与渲染方式同
tests/test_duty_summary_js_behavior.py。本机未安装 Node 或未执行
``npm ci --prefix tests/js`` 时跳过；CI 环境（``CI`` 变量存在）下改为失败，
保证行为测试不会被静默跳过。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.console import web_routes
from src.console.app import create_app
from src.console.security import ConsoleUser, require_console_user

ROOT = Path(__file__).parents[1]
JS_TEST_DIR = ROOT / "tests" / "js"
STATIC_DIR = ROOT / "src" / "console" / "web_static"


def _render_page(monkeypatch: pytest.MonkeyPatch) -> str:
    app = create_app()
    app.dependency_overrides[require_console_user] = lambda: ConsoleUser(
        method="test",
        user_id="admin-id",
        username="admin",
        display_name="测试用户",
        role="admin",
    )
    # /admin/duty-summary 渲染时会顺带补建未来 14 天的班次（写库）；
    # 浏览器端测试只关心模板与脚本渲染，把这一步换成空操作以避免测试写库。
    monkeypatch.setattr(web_routes, "ensure_upcoming_shifts", lambda *args, **kwargs: None)
    response = TestClient(app).get("/admin/duty-summary")
    assert response.status_code == 200, f"页面渲染失败：{response.status_code}"
    return response.text


def _node_or_skip() -> str:
    node = shutil.which("node")
    has_deps = (JS_TEST_DIR / "node_modules" / "jsdom").is_dir()
    if node and has_deps:
        return node
    reason = (
        "未安装 Node" if not node else "未安装 tests/js 依赖"
    ) + "：安装 Node 20+ 后执行 npm ci --prefix tests/js"
    if os.environ.get("CI"):
        pytest.fail(f"CI 中必须运行浏览器端行为测试（{reason}）")
    pytest.skip(reason)


def test_duty_summary_search_behaviour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = _node_or_skip()
    page_html = tmp_path / "duty_summary.html"
    page_html.write_text(_render_page(monkeypatch), encoding="utf-8")

    env = {
        **os.environ,
        "CONSOLE_STATIC_DIR": str(STATIC_DIR),
        "DUTY_SUMMARY_PAGE_HTML": str(page_html),
    }
    result = subprocess.run(
        [
            node,
            "--test",
            "--test-reporter=spec",
            str(JS_TEST_DIR / "duty_summary_search.test.js"),
        ],
        cwd=JS_TEST_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
