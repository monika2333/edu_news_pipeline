from __future__ import annotations

from typing import Any, Optional

from src.adapters.llm_chat import (
    LLMEndpointBlockedError,
    LLMQuotaError,
    LLMRequestError,
)
from src.adapters.llm_endpoint import LLMEndpointKeyMissingError
from src.business_config import BusinessConfigError
from src.notifications.feishu import notify_llm_request_alert

# 发生在请求发出之前的配置类错误：缺少 API Key、接入点主机被白名单拦截、
# 业务配置缺步骤/接入点。它们与具体文章无关，重复请求同一批文章只会得到
# 同样的失败，因此和 HTTP 层的系统性错误同等对待。
ENDPOINT_CONFIG_ERRORS: tuple[type[Exception], ...] = (
    LLMEndpointKeyMissingError,
    LLMEndpointBlockedError,
    BusinessConfigError,
)


def is_systematic_llm_error(exc: Exception) -> bool:
    """Return True when ``exc`` is unrelated to the article being processed.

    Covers systematic :class:`LLMRequestError` values (code/config/endpoint
    capability problems), :class:`LLMQuotaError`, and the configuration errors
    raised before any HTTP request (missing API key, blocked host, broken
    business config). Transient errors (5xx/408/429/timeouts/network), article
    scope errors and non-LLM failures return False and keep the caller's
    existing count/fallback path.
    """

    if isinstance(exc, LLMRequestError):
        return exc.is_systematic
    if isinstance(exc, LLMQuotaError):
        return True
    return isinstance(exc, ENDPOINT_CONFIG_ERRORS)


def is_rate_limit_llm_error(exc: Exception) -> bool:
    """接入点 429 限流（请求层已按 Retry-After/退避重试过仍被拒）。

    这是接入点侧的瞬时负载问题，与文章内容无关。把它计进文章的失败上限，
    一波限流就会把稿件标成 ``external_filtered``（分数 NULL、不再导出）——
    文章被「淘汰」的理由和它自己毫无关系。调用方据此跳过失败计数：只记日志、
    文章保持待处理，下一轮自动重试。

    真正的欠费走 :class:`LLMQuotaError`（见 ``is_systematic_llm_error``），
    不会被这里当成限流吞掉；5xx/超时/网络异常仍按临时错误计入失败，
    这条只豁免 429。"""

    return isinstance(exc, LLMRequestError) and exc.status_code == 429


class SystematicErrorAlert:
    """Send at most one LLM request-error alert per worker run.

    The throttle is an in-memory flag owned by one ``run()`` call. Concurrent
    failures are handled on the main thread (after ``future.result()``), so a
    plain attribute is enough; the cross-run cooldown still lives in the Feishu
    fingerprint state file.
    """

    def __init__(self, *, operation: str, worker: str) -> None:
        self.operation = operation
        self.worker = worker
        self.sent = False
        self.rate_limited = 0
        self._last_rate_limit: Optional[LLMRequestError] = None

    def record_rate_limit(self, exc: Exception) -> None:
        """记一次 429 限流：本身不告警，只留给 :meth:`finish_run` 判断。"""

        if isinstance(exc, LLMRequestError):
            self.rate_limited += 1
            self._last_rate_limit = exc

    def finish_run(self, *, succeeded: int) -> None:
        """本轮收尾：一篇都没成功、且有请求被 429 拒绝时发一条告警。

        429 不再占文章失败名额后，限流若持续不退，文章会一直停在待处理、
        也不会再有任何告警——只能从「导出变少」里察觉。这里只在「整轮没有
        任何成功」时才提醒，零星限流（同轮有成功）不打扰；跨轮的冷却仍由
        飞书指纹状态文件负责，三个步骤撞上同一条 429 文案时共用一个冷却窗口。
        本轮已经发过系统性错误告警时不再重复。
        """

        exc = self._last_rate_limit
        if self.sent or exc is None or succeeded > 0:
            return
        self.sent = True
        _send_request_alert(
            exc,
            operation=(
                f"{self.operation}（本轮 {self.rate_limited} 次请求被 429 限流，"
                "无一成功，文章保持待处理）"
            ),
            worker=self.worker,
        )

    def notify(self, exc: Exception) -> None:
        # 额度错误已有独立的 LLMQuotaError 告警，不重复发，也不占用本轮的
        # 「一条请求错误告警」名额。
        if self.sent or isinstance(exc, LLMQuotaError):
            return
        self.sent = True
        _send_request_alert(exc, operation=self.operation, worker=self.worker)


def _send_request_alert(exc: Exception, *, operation: str, worker: str) -> None:
    if isinstance(exc, LLMRequestError):
        alert_fields: dict[str, Any] = {
            "operation": operation,
            "endpoint_label": exc.endpoint_label,
            "model": exc.model,
            "status_code": exc.status_code,
            "provider_code": exc.provider_code,
            "provider_message": exc.provider_message,
            "request_id": exc.request_id,
        }
    elif isinstance(exc, ENDPOINT_CONFIG_ERRORS):
        # 请求在发出前就失败，没有 HTTP 状态、request id，也拿不到已解析的
        # 接入点与模型：用异常类名当 provider code，消息里显示 unknown。
        alert_fields = {
            "operation": operation,
            "endpoint_label": None,
            "model": None,
            "status_code": None,
            "provider_code": type(exc).__name__,
            "provider_message": str(exc),
            "request_id": None,
        }
    else:  # pragma: no cover - notify() filters quota before reaching here
        return
    try:
        notify_llm_request_alert(**alert_fields)
    except Exception as alert_exc:  # 告警是旁路，失败不能打断步骤
        print(f"[{worker}] LLM request alert failed: {alert_exc}")


__all__ = [
    "ENDPOINT_CONFIG_ERRORS",
    "SystematicErrorAlert",
    "is_rate_limit_llm_error",
    "is_systematic_llm_error",
]
