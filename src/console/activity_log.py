"""控制台窗口里的「操作日志」：把请求翻译成一行能看懂的中文。

uvicorn 自带的访问日志每个请求打一行网址，页面每隔几秒的自动刷新（数条数、
统计、抓取状态）会把真正的人工操作淹没，Windows PowerShell 还会把颜色代码
显示成方框。这里换成：

- 人的写操作（采纳/放弃、编辑、排序、清理、报送存档、设置……）每次一行，
  带时间和操作人，例如 ``12-02 15:58:03  张三  采纳 1 条（综报）``；
- 打开页面记一行，方便看出谁在用控制台；
- 自动刷新类的 GET 请求不显示，只有服务端出错（5xx）时才显示；
- 没有单独翻译的写接口也会显示「调用 METHOD /path」，不会漏。

只影响窗口输出，不写库、不改任何接口行为。``CONSOLE_ACCESS_LOG=raw``
可恢复 uvicorn 原始访问日志（见 ``run_console.py``），本中间件照常输出。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable
from typing import Any, Optional

LOGGER_NAME = "edu_news.console.activity"
STATE_USER_KEY = "console_user"

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_MAX_BODY_BYTES = 64 * 1024

_REPORT_LABELS = {"zongbao": "综报", "wanbao": "晚报"}
_REGION_LABELS = {"internal": "京内", "external": "京外"}
_SENTIMENT_LABELS = {"positive": "正面", "negative": "负面"}
_DECISION_LABELS = {
    "selected": "采纳",
    "backup": "备选",
    "discarded": "放弃",
    "pending": "退回待处理",
}
_DECISION_FIELDS = (
    ("selected_ids", "采纳"),
    ("backup_ids", "备选"),
    ("discarded_ids", "放弃"),
    ("pending_ids", "退回待处理"),
)

_PAGE_LABELS = {
    "/manual_filter": "全量新闻筛选页",
    "/admin/review": "汇总审阅页",
    "/duty": "值班结果筛选页",
    "/admin": "用户与排班页",
    "/admin/users/new": "创建账号页",
    "/admin/settings": "系统设置页",
    "/admin/duty-summary": "值班汇总页",
    "/account": "修改密码页",
    "/submission-archive": "报送存档页",
    "/submission-archive/new": "报送存档页（新建）",
}


_logger_configured = False


def _logger() -> logging.Logger:
    global _logger_configured
    logger = logging.getLogger(LOGGER_NAME)
    if not _logger_configured:
        _logger_configured = True
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(asctime)s  %(message)s", datefmt="%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


# ---------------------------------------------------------------- 文案拼装


def _report(body: dict[str, Any]) -> str:
    label = _REPORT_LABELS.get(str(body.get("report_type") or ""))
    return f"（{label}）" if label else ""


def _bucket(region: Any, sentiment: Any) -> str:
    return f"{_REGION_LABELS.get(str(region), '')}{_SENTIMENT_LABELS.get(str(sentiment), '')}"


def _preview(body: dict[str, Any]) -> str:
    return "预览" if body.get("dry_run") else ""


def _ids_preview(ids: list[Any]) -> str:
    if len(ids) == 1:
        return f" {ids[0]}"
    return ""


def _decide(body: dict[str, Any], _m: re.Match[str]) -> str:
    parts = []
    for field, label in _DECISION_FIELDS:
        ids = body.get(field) or []
        if isinstance(ids, list) and ids:
            parts.append(f"{label} {len(ids)} 条{_ids_preview(ids)}")
    if not parts:
        return f"提交筛选决定{_report(body)}"
    return "、".join(parts) + _report(body)


def _edit(body: dict[str, Any], _m: re.Match[str]) -> str:
    edits = body.get("edits") or {}
    count = len(edits) if isinstance(edits, dict) else 0
    return f"保存摘要修改 {count} 条{_report(body)}"


def _bulk_discard(body: dict[str, Any], _m: re.Match[str]) -> str:
    bucket = _bucket(body.get("region"), body.get("sentiment"))
    return f"{_preview(body)}批量放弃候选新闻 {bucket}".rstrip()


def _bulk_restore(body: dict[str, Any], _m: re.Match[str]) -> str:
    return f"{_preview(body)}批量恢复已放弃新闻"


def _cleanup_candidates(body: dict[str, Any], _m: re.Match[str]) -> str:
    buckets = body.get("buckets") or []
    names = "、".join(
        _bucket(b.get("region"), b.get("sentiment"))
        for b in buckets
        if isinstance(b, dict)
    )
    before = body.get("created_before") or ""
    return f"{_preview(body)}清理旧候选新闻 {names}（{before} 之前）"


def _cleanup_review(body: dict[str, Any], _m: re.Match[str]) -> str:
    buckets = body.get("buckets") or []
    names = "、".join(
        _REPORT_LABELS.get(str(b.get("report_type")), "")
        + _DECISION_LABELS.get(str(b.get("status")), "")
        for b in buckets
        if isinstance(b, dict)
    )
    before = body.get("created_before") or ""
    return f"{_preview(body)}清理旧审阅新闻 {names}（{before} 之前）"


def _duty_review_update(body: dict[str, Any], m: re.Match[str]) -> str:
    article_id = m.group("article_id")
    decision = _DECISION_LABELS.get(str(body.get("decision") or ""))
    if decision:
        return f"值班：{decision} {article_id}{_report(body)}"
    return f"值班：修改稿件 {article_id}"


def _link_decision(body: dict[str, Any], m: re.Match[str]) -> str:
    verb = "确认" if body.get("accepted") else "否决"
    return f"报送存档：{verb}条目 {m.group('item_id')} 的关联稿件"


def _settings(body: dict[str, Any], m: re.Match[str]) -> str:
    return f"保存系统设置「{m.group('section')}」"


def _text(text: str) -> Callable[[dict[str, Any], re.Match[str]], str]:
    return lambda _body, m: text.format(**m.groupdict())


_DUTY = r"/api/duty/shifts/(?P<shift_id>[^/]+)"

_ACTIONS: list[tuple[str, re.Pattern[str], Callable[[dict[str, Any], re.Match[str]], str]]] = [
    # 登录 / 账号
    ("POST", r"/api/auth/login", lambda b, _m: f"登录（账号 {b.get('username') or '?'}）"),
    ("POST", r"/api/auth/logout", _text("退出登录")),
    ("POST", r"/api/auth/register", _text("注册值班账号")),
    ("POST", r"/api/me/change-password", _text("修改自己的密码")),
    # 全量筛选 / 汇总审阅
    ("POST", r"/api/manual_filter/decide", _decide),
    ("POST", r"/api/manual_filter/edit", _edit),
    ("POST", r"/api/manual_filter/order", _text("调整排序")),
    ("POST", r"/api/manual_filter/bulk-discard", _bulk_discard),
    ("POST", r"/api/manual_filter/bulk-restore", _bulk_restore),
    ("POST", r"/api/manual_filter/clear-review-buckets", _text("清空审阅栏")),
    ("POST", r"/api/manual_filter/cleanup-candidates", _cleanup_candidates),
    ("POST", r"/api/manual_filter/cleanup-review-buckets", _cleanup_review),
    ("POST", r"/api/manual_filter/duplicate-check", _text("查重复")),
    ("POST", r"/api/manual_filter/trigger_clustering", _text("手动触发聚类")),
    ("PUT", r"/api/(manual_filter|articles)/score-feedback", _text("提交打分反馈")),
    ("POST", r"/api/(manual_filter|articles)/score-feedback/clear", _text("撤销打分反馈")),
    # 值班筛选
    ("POST", _DUTY + r"/decide", lambda b, m: "值班：" + _decide(b, m)),
    ("POST", _DUTY + r"/edit", lambda b, m: "值班：" + _edit(b, m)),
    ("PUT", _DUTY + r"/order", _text("值班：调整排序")),
    ("POST", _DUTY + r"/bulk-discard", lambda b, m: "值班：" + _bulk_discard(b, m)),
    ("POST", _DUTY + r"/bulk-restore", lambda b, m: "值班：" + _bulk_restore(b, m)),
    ("PUT", _DUTY + r"/reviews/(?P<article_id>.+)", _duty_review_update),
    ("POST", _DUTY + r"/duplicate-check", _text("值班：查重复")),
    ("POST", _DUTY + r"/finalizations", lambda b, m: f"值班：提交本班结果{_report(b)}"),
    ("POST", _DUTY + r"/finalizations/(?P<batch_id>[^/]+)/restore", _text("值班：撤回已提交的结果")),
    ("PUT", _DUTY + r"/score-feedback", _text("值班：提交打分反馈")),
    ("POST", _DUTY + r"/score-feedback/clear", _text("值班：撤销打分反馈")),
    # 值班汇总
    ("PATCH", r"/api/admin/duty-summary/discard", _text("值班汇总：放弃一条")),
    ("PATCH", r"/api/admin/duty-summary/discard-bulk", _text("值班汇总：批量放弃")),
    ("POST", r"/api/admin/duty-summary/import-preview", _text("值班汇总：预览导入")),
    ("POST", r"/api/admin/duty-summary/import", _text("值班汇总：导入到汇总审阅")),
    # 报送存档
    ("POST", r"/api/submission-archive/parse", _text("报送存档：解析报送原文")),
    ("POST", r"/api/submission-archive/reports", _text("报送存档：保存一期报送")),
    ("POST", r"/api/submission-archive/items/(?P<item_id>[^/]+)/link-decision", _link_decision),
    ("POST", r"/api/submission-archive/items/(?P<item_id>[^/]+)/manual-link", _text("报送存档：给条目 {item_id} 手动关联稿件")),
    ("DELETE", r"/api/submission-archive/items/(?P<item_id>[^/]+)/manual-link", _text("报送存档：取消条目 {item_id} 的手动关联")),
    ("PATCH", r"/api/submission-archive/items/(?P<item_id>[^/]+)", _text("报送存档：修改条目 {item_id}")),
    ("POST", r"/api/submission-archive/items/(?P<item_id>[^/]+)/prior-match-decision", _text("报送存档：判定条目 {item_id} 的往期相似稿")),
    ("POST", r"/api/submission-archive/duplicates/(?P<article_id>.+)/dismiss", _text("报送存档：忽略稿件 {article_id} 的重复提示")),
    # 系统设置 / 提示词 / 运行
    ("PUT", r"/api/admin/settings/(?P<section>[^/]+)", _settings),
    ("POST", r"/api/admin/settings/llm_models/test", _text("测试大模型连接")),
    ("POST", r"/api/admin/crawl-accounts", _text("新增抓取账号")),
    ("POST", r"/api/admin/crawl-accounts/preview", _text("预览抓取账号")),
    ("POST", r"/api/admin/crawl-accounts/bulk", _text("批量新增抓取账号")),
    ("POST", r"/api/admin/crawl-accounts/refresh-names", _text("刷新抓取账号名称")),
    ("PATCH", r"/api/admin/crawl-accounts/(?P<account_id>[^/]+)", _text("修改抓取账号 {account_id}")),
    ("DELETE", r"/api/admin/crawl-accounts/(?P<account_id>[^/]+)", _text("删除抓取账号 {account_id}")),
    ("PUT", r"/api/admin/prompts/(?P<prompt_key>[^/]+)", _text("保存提示词「{prompt_key}」")),
    ("POST", r"/api/admin/prompts/(?P<prompt_key>[^/]+)/test", _text("试跑提示词「{prompt_key}」")),
    ("POST", r"/runs/trigger", _text("手动触发流水线")),
    # 用户与排班
    ("POST", r"/api/admin/users", _text("创建账号")),
    ("PATCH", r"/api/admin/users/(?P<user_id>[^/]+)", _text("修改账号 {user_id}")),
    ("DELETE", r"/api/admin/users/(?P<user_id>[^/]+)", _text("删除账号 {user_id}")),
    ("POST", r"/api/admin/users/(?P<user_id>[^/]+)/reset-password", _text("重置账号 {user_id} 的密码")),
    ("PUT", r"/api/admin/schedules", _text("保存排班表")),
    ("POST", r"/api/admin/shifts", _text("新增班次")),
    ("POST", r"/api/admin/shifts/generate", _text("按排班生成班次")),
    ("PATCH", r"/api/admin/shifts/(?P<shift_id>[^/]+)", _text("修改班次 {shift_id}")),
]

_COMPILED = [(method, re.compile(pattern + r"/?"), fn) for method, pattern, fn in _ACTIONS]


def _page_label(path: str) -> Optional[str]:
    if path in _PAGE_LABELS:
        return _PAGE_LABELS[path]
    if path.startswith("/submission-archive/"):
        return "报送存档页"
    return None


def describe_request(
    method: str,
    path: str,
    status_code: int,
    body: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """返回要打印的中文描述；返回 None 表示这条请求不显示。"""
    method = method.upper()
    body = body if isinstance(body, dict) else {}

    if method not in _WRITE_METHODS:
        if status_code >= 500:
            return f"出错：{method} {path}（状态 {status_code}）"
        if method == "GET" and status_code == 200:
            page = _page_label(path)
            if page:
                return f"打开{page}"
        return None

    text: Optional[str] = None
    for pattern_method, pattern, fn in _COMPILED:
        if pattern_method != method:
            continue
        match = pattern.fullmatch(path)
        if match:
            try:
                text = fn(body, match)
            except Exception:  # 日志文案出错不能影响请求
                text = None
            break
    if not text:
        text = f"调用 {method} {path}"
    if status_code >= 400:
        text = f"{text} —— 失败（状态 {status_code}）"
    return text


def _actor_name(state: dict[str, Any]) -> str:
    user = state.get(STATE_USER_KEY)
    if user is None:
        return "未登录"
    return str(getattr(user, "display_name", "") or getattr(user, "username", "") or "未知用户")


class ActivityLogMiddleware:
    """纯 ASGI 中间件：请求结束后按 :func:`describe_request` 打一行中文日志。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "")
        # 鉴权依赖把登录用户放进 request.state（即 scope["state"]），这里先建好同一个 dict
        state = scope.setdefault("state", {})
        chunks: list[bytes] = []
        size = 0
        status_holder = {"code": 500}

        async def receive_wrapper() -> Any:
            nonlocal size
            message = await receive()
            if method in _WRITE_METHODS and message.get("type") == "http.request":
                data = message.get("body") or b""
                if size + len(data) <= _MAX_BODY_BYTES:
                    chunks.append(data)
                size += len(data)
            return message

        async def send_wrapper(message: Any) -> None:
            if message.get("type") == "http.response.start":
                status_holder["code"] = int(message.get("status") or 0)
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            try:
                self._emit(method, path, status_holder["code"], chunks, size, state)
            except Exception:  # 日志永远不能拖垮请求
                pass

    @staticmethod
    def _emit(
        method: str,
        path: str,
        status_code: int,
        chunks: list[bytes],
        size: int,
        state: Any,
    ) -> None:
        body: Optional[dict[str, Any]] = None
        if chunks and size <= _MAX_BODY_BYTES:
            try:
                parsed = json.loads(b"".join(chunks).decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
            except (ValueError, UnicodeDecodeError):
                body = None
        text = describe_request(method, path, status_code, body)
        if not text:
            return
        actor = _actor_name(state if isinstance(state, dict) else {})
        _logger().info("%s  %s", actor, text)


__all__ = ["ActivityLogMiddleware", "describe_request", "STATE_USER_KEY"]
