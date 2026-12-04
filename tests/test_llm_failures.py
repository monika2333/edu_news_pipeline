from __future__ import annotations

import pytest

from src.adapters.llm_chat import (
    LLM_SCOPE_ARTICLE,
    LLM_SCOPE_SYSTEMATIC,
    LLMEndpointBlockedError,
    LLMQuotaError,
    LLMRequestError,
    build_llm_request_error,
)
from src.adapters.llm_endpoint import LLMEndpointKeyMissingError
from src.business_config import BusinessConfigError
from src.workers import llm_failures


def _systematic_request_error() -> LLMRequestError:
    return LLMRequestError(
        operation="external_filter:internal_positive",
        model="deepseek-flash",
        status_code=400,
        scope=LLM_SCOPE_SYSTEMATIC,
        retryable=False,
        endpoint_label="DeepSeek",
        provider_code="invalid_request_error",
        provider_message="This response_format type is unavailable now",
        request_id="req-systematic-1",
    )


def _article_request_error() -> LLMRequestError:
    return LLMRequestError(
        operation="external_filter:external_positive",
        model="model-a",
        status_code=400,
        scope=LLM_SCOPE_ARTICLE,
        retryable=False,
        provider_message="This model's maximum context length is 8192 tokens",
    )


def _retryable_request_error() -> LLMRequestError:
    return LLMRequestError(
        operation="summarize",
        model="model-a",
        status_code=503,
        scope=LLM_SCOPE_SYSTEMATIC,
        retryable=True,
        provider_message="upstream unavailable",
    )


_SYSTEMATIC_ERRORS = [
    _systematic_request_error(),
    LLMQuotaError(
        operation="summarize",
        model="model-a",
        status_code=402,
        response_text="Insufficient Balance",
    ),
    LLMEndpointKeyMissingError("Missing LLM API key for endpoint 'DeepSeek'"),
    LLMEndpointBlockedError("接入点主机不在 LLM_ALLOWED_HOSTS 白名单内"),
    BusinessConfigError("缺少模型配置步骤：beijing_gate"),
]

_NON_SYSTEMATIC_ERRORS = [
    _article_request_error(),
    _retryable_request_error(),
    RuntimeError("model returned empty response"),
    TimeoutError("read timed out"),
]


@pytest.mark.parametrize(
    "error",
    _SYSTEMATIC_ERRORS,
    ids=["request", "quota", "missing_key", "blocked_host", "business_config"],
)
def test_is_systematic_llm_error_detects_systematic_failures(error: Exception) -> None:
    assert llm_failures.is_systematic_llm_error(error) is True


@pytest.mark.parametrize(
    "error",
    _NON_SYSTEMATIC_ERRORS,
    ids=["article_scope", "retryable", "runtime", "timeout"],
)
def test_is_systematic_llm_error_rejects_article_and_transient_failures(
    error: Exception,
) -> None:
    assert llm_failures.is_systematic_llm_error(error) is False


def _rate_limit_request_error() -> LLMRequestError:
    return LLMRequestError(
        operation="external_filter:internal_positive",
        model="deepseek-v4-1-flash-1017",
        status_code=429,
        scope=LLM_SCOPE_SYSTEMATIC,
        retryable=True,
        endpoint_label="万博AI（实验室账号）",
        provider_code="429",
        provider_message="请求过于频繁，请稍后再试",
    )


def test_is_rate_limit_llm_error_only_matches_429() -> None:
    assert llm_failures.is_rate_limit_llm_error(_rate_limit_request_error()) is True
    # 5xx/超时仍按临时错误计入文章失败；额度错误另有 systematic 通道，不能被这里吞掉
    assert llm_failures.is_rate_limit_llm_error(_retryable_request_error()) is False
    assert llm_failures.is_rate_limit_llm_error(RuntimeError("boom")) is False
    assert (
        llm_failures.is_rate_limit_llm_error(
            LLMQuotaError(
                operation="summarize",
                model="model-a",
                status_code=429,
                response_text="余额不足",
            )
        )
        is False
    )


def test_rate_limit_error_is_recognized_from_real_gateway_body() -> None:
    # 万博网关限流时返回的 JSON（不是 quota 文案）：构造出的就是可重试的
    # LLMRequestError，external_filter 据此跳过文章失败计数
    error = build_llm_request_error(
        status_code=429,
        response_text='{"code":429,"message":"请求过于频繁，请稍后再试"}',
        operation="external_filter:internal_positive",
        model="deepseek-v4-1-flash-1017",
        endpoint_label="万博AI（实验室账号）",
    )
    assert error.retryable is True
    assert llm_failures.is_rate_limit_llm_error(error) is True


def test_systematic_error_alert_sends_at_most_once_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts: list[dict[str, object]] = []
    monkeypatch.setattr(
        llm_failures,
        "notify_llm_request_alert",
        lambda **kwargs: alerts.append(kwargs) or True,
    )
    alert = llm_failures.SystematicErrorAlert(
        operation="external_filter",
        worker="external_filter",
    )

    alert.notify(_systematic_request_error())
    alert.notify(_systematic_request_error())
    alert.notify(BusinessConfigError("broken"))

    assert len(alerts) == 1
    assert alerts[0]["operation"] == "external_filter"


def test_systematic_error_alert_skips_quota_without_using_the_run_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts: list[dict[str, object]] = []
    monkeypatch.setattr(
        llm_failures,
        "notify_llm_request_alert",
        lambda **kwargs: alerts.append(kwargs) or True,
    )
    alert = llm_failures.SystematicErrorAlert(
        operation="summarize",
        worker="summarize",
    )

    alert.notify(
        LLMQuotaError(
            operation="summarize",
            model="model-a",
            status_code=402,
            response_text="Insufficient Balance",
        )
    )
    alert.notify(_systematic_request_error())

    assert len(alerts) == 1
    assert alerts[0]["operation"] == "summarize"


def test_systematic_error_alert_swallows_delivery_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken_alert(**kwargs: object) -> bool:
        raise RuntimeError("feishu down")

    monkeypatch.setattr(llm_failures, "notify_llm_request_alert", broken_alert)
    alert = llm_failures.SystematicErrorAlert(
        operation="summarize",
        worker="summarize",
    )

    alert.notify(BusinessConfigError("broken"))

    assert "LLM request alert failed: feishu down" in capsys.readouterr().out


def _recording_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[llm_failures.SystematicErrorAlert, list[dict[str, object]]]:
    alerts: list[dict[str, object]] = []
    monkeypatch.setattr(
        llm_failures,
        "notify_llm_request_alert",
        lambda **kwargs: alerts.append(kwargs) or True,
    )
    alert = llm_failures.SystematicErrorAlert(
        operation="external_filter",
        worker="external_filter",
    )
    return alert, alerts


def test_finish_run_alerts_once_when_every_request_was_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert, alerts = _recording_alert(monkeypatch)

    alert.record_rate_limit(_rate_limit_request_error())
    alert.record_rate_limit(_rate_limit_request_error())
    alert.finish_run(succeeded=0)
    alert.finish_run(succeeded=0)

    assert len(alerts) == 1
    assert alerts[0]["status_code"] == 429
    assert alerts[0]["provider_message"] == "请求过于频繁，请稍后再试"
    assert "2 次请求被 429 限流" in str(alerts[0]["operation"])


def test_finish_run_stays_quiet_when_some_requests_succeeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert, alerts = _recording_alert(monkeypatch)

    alert.record_rate_limit(_rate_limit_request_error())
    alert.finish_run(succeeded=1)

    assert alerts == []


def test_finish_run_without_rate_limits_does_not_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert, alerts = _recording_alert(monkeypatch)

    alert.finish_run(succeeded=0)

    assert alerts == []


def test_finish_run_does_not_repeat_after_systematic_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert, alerts = _recording_alert(monkeypatch)

    alert.notify(_systematic_request_error())
    alert.record_rate_limit(_rate_limit_request_error())
    alert.finish_run(succeeded=0)

    assert len(alerts) == 1
    assert alerts[0]["status_code"] == 400
