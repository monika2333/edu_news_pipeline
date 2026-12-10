from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator, Optional

import pytest

from src.business_config import SOURCE_BY_KEY, SOURCE_CATALOG, validate_crawl_sources
from src.workers import crawl_sources


EMPTY_STATS: crawl_sources.CrawlStats = {
    "consumed": 0,
    "ok": 0,
    "failed": 0,
    "skipped": 0,
}
STRATEGY_FIELDS = (
    "details_in_list",
    "load_existing_ids",
    "skip_existing_ids",
    "count_prepare_errors",
    "count_feed_errors",
    "continue_after_feed_error",
    "missing_ids_fallback",
    "detail_delay",
    "delay_after_failure",
    "delay_after_last",
)
DEFAULT_STRATEGY = {
    "details_in_list": False,
    "load_existing_ids": True,
    "skip_existing_ids": False,
    "count_prepare_errors": False,
    "count_feed_errors": True,
    "continue_after_feed_error": False,
    "missing_ids_fallback": "raise",
    "detail_delay": 0.0,
    "delay_after_failure": False,
    "delay_after_last": False,
}
LINKED_SOURCES = {
    "21jingji": (
        "jingji_list_items",
        "jingji_make_article_id",
        "jingji_feed_item_to_row",
        "jingji_fetch_detail",
        "jingji_build_detail_update",
    ),
    "beijinghao": (
        "beijinghao_list_items",
        "beijinghao_make_article_id",
        "beijinghao_feed_item_to_row",
        "beijinghao_fetch_detail",
        "beijinghao_build_detail_update",
    ),
    "btime": (
        "btime_list_items",
        "btime_make_article_id",
        "btime_feed_item_to_row",
        "btime_fetch_detail",
        "btime_build_detail_update",
    ),
    "chinadaily": (
        "cd_list_items",
        "cd_make_article_id",
        "cd_feed_item_to_row",
        "cd_fetch_detail",
        "cd_build_detail_update",
    ),
    "chinanews": (
        "cn_list_items",
        "cn_make_article_id",
        "cn_feed_item_to_row",
        "cn_fetch_detail",
        "cn_build_detail_update",
    ),
    "chinanews_xj": (
        "cn_xj_list_items",
        "cn_xj_make_article_id",
        "cn_xj_feed_item_to_row",
        "cn_xj_fetch_detail",
        "cn_xj_build_detail_update",
    ),
    "jyb": (
        "jyb_list_items",
        "jyb_make_article_id",
        "jyb_feed_item_to_row",
        "jyb_fetch_detail",
        "jyb_build_detail_update",
    ),
    "xinhua": (
        "xinhua_list_items",
        "xinhua_make_article_id",
        "xinhua_feed_item_to_row",
        "xinhua_fetch_detail",
        "xinhua_build_detail_update",
    ),
    # xinhua_edu 预期接线：list 回调专属（xinhua_edu_list_items，桩 marker
    # 为 "xinhua_edu"）；其余四个回调复用 xinhua_*，桩 marker 为 "xinhua"
    # （见 CALLBACK_OWNER_OVERRIDES）。接线若被错接到别的来源（如
    # stdaily_*），桩 marker 会暴露出不属于本来源的名字而被断言抓住。
    "xinhua_edu": (
        "xinhua_edu_list_items",
        "xinhua_make_article_id",
        "xinhua_feed_item_to_row",
        "xinhua_fetch_detail",
        "xinhua_build_detail_update",
    ),
    "stdaily": (
        "stdaily_list_items",
        "stdaily_make_article_id",
        "stdaily_feed_item_to_row",
        "stdaily_fetch_detail",
        "stdaily_build_detail_update",
    ),
}

# 复用他源回调的来源 → 回调名所属来源。桩与断言都按这个归属绑定 marker，
# 而不是从 item.url 推导：从 URL 推导时，接线接到任何来源的桩都返回同样的
# marker，注册表里 name 字段接错（N1-N5 类变异）会静默通过。
CALLBACK_OWNER_OVERRIDES = {"xinhua_edu": "xinhua"}


def _callback_owner(source: str) -> str:
    """Return the source that owns `source`'s non-list callbacks."""

    return CALLBACK_OWNER_OVERRIDES.get(source, source)


@contextmanager
def _worker_session(*_args: Any, **_kwargs: Any) -> Iterator[None]:
    yield


@pytest.fixture
def run_adapter(monkeypatch: pytest.MonkeyPatch) -> object:
    adapter = SimpleNamespace(
        ingest=SimpleNamespace(get_seen_raw_tokens=lambda: {"seen-token"})
    )
    account = SimpleNamespace(
        normalized_identifier="account-id",
        profile_url="https://example.test/account",
        original_input="account-id",
    )
    business_config = SimpleNamespace(
        crawl_sources=("toutiao",),
        accounts={
            "toutiao": (account,),
            "tencent": (account,),
            "btime": (account,),
            "beijinghao": (account,),
            "xinjinghao": (account,),
            "chinadaily": (account,),
            "qianlong": (account,),
            "21jingji": (account,),
        },
        education_keywords=(),
    )
    monkeypatch.setattr(
        crawl_sources,
        "get_settings",
        lambda: SimpleNamespace(process_limit=None),
    )
    monkeypatch.setattr(crawl_sources, "get_adapter", lambda: adapter)
    monkeypatch.setattr(crawl_sources, "get_business_config", lambda: business_config)
    monkeypatch.setattr(crawl_sources, "worker_session", _worker_session)
    # 电子报 flow 会在 _run_source_flow 之前先定位刊期（线上是真实请求），
    # 注册表测试只验证接线，必须在这里桩掉，否则会打真实站点
    monkeypatch.setattr(crawl_sources, "bjrb_list_issue_items", lambda **_kwargs: [])
    monkeypatch.setattr(crawl_sources, "bjwb_list_issue_items", lambda **_kwargs: [])
    monkeypatch.setattr(crawl_sources, "bjd_epaper_list_issue_items", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(crawl_sources, "xjb_list_issue_items", lambda **_kwargs: [])
    monkeypatch.setenv("TOUTIAO_SHOW_BROWSER", "yes")
    monkeypatch.setenv("TOUTIAO_FETCH_TIMEOUT", "21")
    monkeypatch.setenv("TOUTIAO_LANG", "zh-test")
    monkeypatch.setenv("TENCENT_DETAIL_DELAY", "0.75")
    monkeypatch.setenv("CRAWL_FIRST_RUN_LIMIT", "6")
    monkeypatch.setenv("GMW_BASE_URL", "https://gmw.test/list")
    monkeypatch.setenv("GMW_TIMEOUT", "12.5")
    monkeypatch.setenv("GMW_EXISTING_CONSECUTIVE_STOP", "6")
    monkeypatch.setenv("QIANLONG_BASE_URL", "https://qianlong.test/list")
    monkeypatch.setenv("QIANLONG_TIMEOUT", "13.5")
    monkeypatch.setenv("QIANLONG_DELAY", "0.35")
    monkeypatch.setenv("QIANLONG_PAGES", "8")
    monkeypatch.setenv("QIANLONG_MAX_PAGES", "9")
    monkeypatch.setenv("QIANLONG_EXISTING_CONSECUTIVE_STOP", "7")
    monkeypatch.setenv("BJRB_TIMEOUT", "14.5")
    monkeypatch.setenv("BJRB_DELAY", "0.45")
    monkeypatch.setenv("BJWB_TIMEOUT", "14.5")
    monkeypatch.setenv("BJWB_DELAY", "0.45")
    monkeypatch.setenv("BJSB_TIMEOUT", "14.5")
    monkeypatch.setenv("BJSB_DELAY", "0.45")
    monkeypatch.setenv("BJQN_TIMEOUT", "14.5")
    monkeypatch.setenv("BJQN_DELAY", "0.45")
    monkeypatch.setenv("FZXB_TIMEOUT", "14.5")
    monkeypatch.setenv("FZXB_DELAY", "0.45")
    monkeypatch.setenv("XJB_TIMEOUT", "14.5")
    monkeypatch.setenv("XJB_DELAY", "0.55")
    monkeypatch.setenv("ZGJSB_TIMEOUT", "14.5")
    monkeypatch.setenv("ZGJSB_DELAY", "0.35")
    return adapter


def _patch_linked_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    for source, callback_names in LINKED_SOURCES.items():
        list_name, make_id_name, feed_name, fetch_name, build_name = callback_names
        # 桩的 marker 按回调名所属来源绑定（默认参数在 patch 时定值），
        # 不从 URL 推导——否则注册表 name 字段接错测不出来。
        # xinhua 与 xinhua_edu 共用的四个回调名都归属 xinhua，两个来源的
        # 迭代各打一次同名桩，绑定的 marker 相同，不存在相互覆盖问题；
        # list_items 的回调名各来源唯一，绑定到来源本身。
        owner = _callback_owner(source)

        def list_items(*, marker: str = source, **_kwargs: Any) -> list[str]:
            return [marker]

        def make_article_id(_url: str, *, marker: str = owner) -> str:
            return f"{marker}:id"

        def feed_item_to_row(
            _item: Any,
            article_id: str,
            *,
            fetched_at: datetime,
            marker: str = owner,
        ) -> dict[str, Any]:
            return {"callback": marker, "article_id": article_id, "fetched_at": fetched_at}

        def fetch_detail(_url: str, *, marker: str = owner) -> dict[str, str]:
            return {"callback": marker}

        def build_detail_update(
            _item: Any,
            article_id: str,
            payload: dict[str, str],
            *,
            detail_fetched_at: datetime,
            marker: str = owner,
        ) -> dict[str, Any]:
            return {
                "callback": marker,
                "article_id": article_id,
                "detail_fetched_at": detail_fetched_at,
                "payload_callback": payload["callback"],
            }

        monkeypatch.setattr(crawl_sources, list_name, list_items)
        monkeypatch.setattr(crawl_sources, make_id_name, make_article_id)
        monkeypatch.setattr(crawl_sources, feed_name, feed_item_to_row)
        monkeypatch.setattr(crawl_sources, fetch_name, fetch_detail)
        monkeypatch.setattr(crawl_sources, build_name, build_detail_update)


@pytest.mark.parametrize(
    ("dispatch_key", "source", "display_name", "strategy_overrides"),
    [
        ("21jingji", "21jingji", "21jingji", {"count_feed_errors": False}),
        ("beijinghao", "beijinghao", "Beijinghao", {"count_feed_errors": False}),
        ("xinjinghao", "xinjinghao", "Xinjinghao", {"details_in_list": True}),
        ("bjrb", "bjrb", "Beijing Daily", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("bjwb", "bjwb", "Beijing Evening News", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("bjsb", "bjsb", "Beijing Business Today", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("bjqn", "bjqn", "Beijing Youth Daily", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("fzxb", "fzxb", "Beijing Sub-center News", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("zgjsb", "zgjsb", "China Teacher", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.35}),
        ("xjb", "xjb", "Beijing News Epaper", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.55}),
        ("btime", "btime", "Btime", {"count_feed_errors": False}),
        ("chinadaily", "chinadaily", "China Daily", {"count_feed_errors": False}),
        ("chinanews", "chinanews", "ChinaNews", {"count_feed_errors": False}),
        ("chinanews_xj", "chinanews_xj", "ChinaNews Xinjiang", {"count_feed_errors": False}),
        ("gmw", "gmw", "Guangming Daily", {"details_in_list": True}),
        ("jyb", "jyb", "JYB", {"count_feed_errors": False}),
        ("ldwb", "ldwb", "Laodong Wubao", {"details_in_list": True, "skip_existing_ids": True, "continue_after_feed_error": True}),
        ("qianlong", "qianlong", "Qianlong", {"details_in_list": True}),
        ("tencent", "tencent", "Tencent", {"count_prepare_errors": True, "missing_ids_fallback": "none", "detail_delay": 0.75, "delay_after_failure": True, "delay_after_last": True}),
        ("toutiao", "toutiao", "Toutiao", {"count_prepare_errors": True}),
        ("xinhua", "xinhua", "Xinhua Beijing", {"count_feed_errors": False}),
        ("xinhua_edu", "xinhua_edu", "Xinhua Education", {"count_feed_errors": False}),
        ("stdaily", "stdaily", "Stdaily", {"count_feed_errors": False}),
        ("beijingdaily", "bjrb", "Beijing Daily", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("beijingwanbao", "bjwb", "Beijing Evening News", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.45}),
        ("chinateacher", "zgjsb", "China Teacher", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.35}),
        ("bjnews", "xjb", "Beijing News Epaper", {"load_existing_ids": False, "count_prepare_errors": True, "missing_ids_fallback": "all", "detail_delay": 0.55}),
        ("laodongwubao", "ldwb", "Laodong Wubao", {"details_in_list": True, "skip_existing_ids": True, "continue_after_feed_error": True}),
        ("qq", "tencent", "Tencent", {"count_prepare_errors": True, "missing_ids_fallback": "none", "detail_delay": 0.75, "delay_after_failure": True, "delay_after_last": True}),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_every_dispatch_key_preserves_source_flow_strategy_and_callbacks(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
    dispatch_key: str,
    source: str,
    display_name: str,
    strategy_overrides: dict[str, Any],
) -> None:
    del run_adapter
    calls: list[crawl_sources.SourceFlow] = []
    _patch_linked_callbacks(monkeypatch)

    def record_flow(**kwargs: Any) -> crawl_sources.CrawlStats:
        calls.append(kwargs["flow"])
        return EMPTY_STATS.copy()

    monkeypatch.setattr(crawl_sources, "_run_source_flow", record_flow)

    crawl_sources.run(limit=7, sources=[dispatch_key], pages=3)

    assert len(calls) == 1, f"{dispatch_key} should dispatch exactly one SourceFlow"
    flow = calls[0]
    assert flow.source == source, f"{dispatch_key} dispatched source {flow.source!r}"
    assert flow.display_name == display_name, f"{dispatch_key} display name changed"
    expected_strategy = DEFAULT_STRATEGY | strategy_overrides
    actual_strategy = {field: getattr(flow, field) for field in STRATEGY_FIELDS}
    assert actual_strategy == expected_strategy, f"{dispatch_key} strategy changed"

    if source in LINKED_SOURCES:
        item = SimpleNamespace(url=f"https://{source}.test/item")
        fetched_at = datetime(2026, 9, 10, tzinfo=timezone.utc)
        # list 回调专属本来源；其余四个回调按回调名所属来源断言
        # （xinhua_edu 复用 xinhua_*，预期 marker 为 "xinhua"）。
        owner = _callback_owner(source)
        assert flow.list_items(2, {"existing"}) == [source]
        article_id, feed_row = flow.prepare_feed(item, fetched_at)
        assert article_id == f"{owner}:id"
        assert feed_row["callback"] == owner
        detail_row = flow.fetch_detail(item, article_id, fetched_at)
        assert detail_row["callback"] == owner
        assert detail_row["payload_callback"] == owner


@pytest.mark.parametrize(
    ("source", "runner_name", "extra_kwargs", "linked_source"),
    [
        ("21jingji", "_run_registered_linked_page_flow", {"pages": 3}, "21jingji"),
        ("beijinghao", "_run_registered_linked_page_flow", {"pages": 3}, "beijinghao"),
        ("xinjinghao", "_run_xinjinghao_flow", {"pages": 3}, None),
        ("bjrb", "_run_bjrb_flow", {"timeout_value": 14.5, "delay_value": 0.45}, None),
        ("bjwb", "_run_bjwb_flow", {"timeout_value": 14.5, "delay_value": 0.45}, None),
        ("bjsb", "_run_bjd_epaper_flow", {"paper_key": "bjsb", "timeout_value": 14.5, "delay_value": 0.45}, None),
        ("bjqn", "_run_bjd_epaper_flow", {"paper_key": "bjqn", "timeout_value": 14.5, "delay_value": 0.45}, None),
        ("fzxb", "_run_bjd_epaper_flow", {"paper_key": "fzxb", "timeout_value": 14.5, "delay_value": 0.45}, None),
        ("zgjsb", "_run_zgjsb_flow", {"timeout_value": 14.5, "delay_value": 0.35}, None),
        ("xjb", "_run_xjb_flow", {"timeout_value": 14.5, "delay_value": 0.55}, None),
        ("btime", "_run_registered_linked_page_flow", {"pages": 3}, "btime"),
        ("chinadaily", "_run_registered_linked_page_flow", {"pages": 3}, "chinadaily"),
        ("chinanews", "_run_registered_linked_page_flow", {"pages": 3}, "chinanews"),
        ("chinanews_xj", "_run_registered_linked_page_flow", {"pages": 3}, "chinanews_xj"),
        ("gmw", "_run_gmw_flow", {"base_url": "https://gmw.test/list", "timeout_value": 12.5}, None),
        ("jyb", "_run_registered_linked_page_flow", {"pages": 3}, "jyb"),
        ("ldwb", "_run_ldwb_flow", {}, None),
        ("qianlong", "_run_qianlong_flow", {"timeout_value": 13.5, "delay_value": 0.35, "pages_hint": 3, "consecutive_stop": 7}, None),
        ("tencent", "_run_tencent_flow", {"pages": 3}, None),
        ("toutiao", "_run_toutiao_flow", {"show_browser": True, "timeout_value": 21, "lang": "zh-test"}, None),
        ("xinhua", "_run_registered_linked_page_flow", {"pages": 3}, "xinhua"),
        ("xinhua_edu", "_run_registered_linked_page_flow", {"pages": 3}, "xinhua_edu"),
        ("stdaily", "_run_registered_linked_page_flow", {"pages": 3}, "stdaily"),
    ],
)
def test_registry_passes_each_runner_its_current_arguments(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
    source: str,
    runner_name: str,
    extra_kwargs: dict[str, Any],
    linked_source: Optional[str],
) -> None:
    calls: list[dict[str, Any]] = []

    expected_kwargs = dict(extra_kwargs)
    if source in {"toutiao", "tencent", "btime", "beijinghao", "xinjinghao", "chinadaily", "qianlong", "21jingji"}:
        expected_kwargs["accounts"] = crawl_sources.get_business_config().accounts[source]
    if source in {"toutiao", "tencent"}:
        expected_kwargs.update(
            seen_tokens={"seen-token"},
            first_run_limit=6,
        )

    def record_runner(**kwargs: Any) -> crawl_sources.CrawlStats:
        calls.append(kwargs)
        return EMPTY_STATS.copy()

    monkeypatch.setattr(crawl_sources, runner_name, record_runner)

    crawl_sources.run(limit=7, sources=[source], pages=3)

    if linked_source is not None:
        config = calls[0].pop("config")
        assert config.source == linked_source, f"{source} linked-page config changed"
    assert calls == [
        {
            "adapter": run_adapter,
            "keywords": (),
            "remaining_limit": 7,
            **expected_kwargs,
        }
    ], f"{source} runner arguments changed"


@pytest.mark.parametrize(
    ("qianlong_pages", "qianlong_max_pages", "expected_pages"),
    [("8", "9", 8), (None, "9", 9)],
)
def test_qianlong_pages_prefers_primary_env_then_falls_back_to_legacy_env(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
    qianlong_pages: Optional[str],
    qianlong_max_pages: str,
    expected_pages: int,
) -> None:
    del run_adapter
    calls: list[dict[str, Any]] = []
    if qianlong_pages is None:
        monkeypatch.delenv("QIANLONG_PAGES", raising=False)
    else:
        monkeypatch.setenv("QIANLONG_PAGES", qianlong_pages)
    monkeypatch.setenv("QIANLONG_MAX_PAGES", qianlong_max_pages)
    monkeypatch.setattr(
        crawl_sources,
        "_run_qianlong_flow",
        lambda **kwargs: calls.append(kwargs) or EMPTY_STATS.copy(),
    )

    crawl_sources.run(limit=7, sources=["qianlong"], pages=None)

    assert len(calls) == 1
    assert calls[0]["pages_hint"] == expected_pages


def test_invalid_bjrb_timeout_falls_back_to_current_default(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
) -> None:
    del run_adapter
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv("BJRB_TIMEOUT", "abc")
    monkeypatch.setattr(
        crawl_sources,
        "_run_bjrb_flow",
        lambda **kwargs: calls.append(kwargs) or EMPTY_STATS.copy(),
    )

    crawl_sources.run(limit=7, sources=["bjrb"])

    assert len(calls) == 1
    assert calls[0]["timeout_value"] == 20.0


def test_m8_sources_execute_in_database_order_without_sorting(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
) -> None:
    del run_adapter
    calls: list[str] = []
    for source in ("qianlong", "chinanews", "gmw"):
        registration = crawl_sources._SOURCE_REGISTRY[source]

        def record_runner(*, marker: str = source, **_kwargs: Any) -> crawl_sources.CrawlStats:
            calls.append(marker)
            return EMPTY_STATS.copy()

        monkeypatch.setattr(crawl_sources, registration.runner_name, record_runner)

    crawl_sources.run(sources=["qianlong", "chinanews", "gmw"])

    assert calls == ["qianlong", "chinanews", "gmw"]


def test_f8_default_sources_execute_in_database_order_without_sorting(
    monkeypatch: pytest.MonkeyPatch,
    run_adapter: object,
) -> None:
    del run_adapter
    calls: list[str] = []
    source_order = ("qianlong", "chinanews", "gmw")
    monkeypatch.setattr(
        crawl_sources,
        "get_business_config",
        lambda: SimpleNamespace(crawl_sources=source_order, accounts={}, education_keywords=()),
    )
    for source in source_order:
        registration = crawl_sources._SOURCE_REGISTRY[source]

        def record_runner(
            *,
            marker: str = source,
            **_kwargs: Any,
        ) -> crawl_sources.CrawlStats:
            calls.append(marker)
            return EMPTY_STATS.copy()

        monkeypatch.setattr(crawl_sources, registration.runner_name, record_runner)

    crawl_sources.run(sources=None)

    assert calls == list(source_order)


def test_xinhua_edu_catalog_entry_follows_xinhua_and_stays_disabled_by_default() -> None:
    # T11：目录里紧跟 xinhua；不在已保存的 crawl_sources 列表里就不会被启用。
    keys = [item.key for item in SOURCE_CATALOG]
    assert keys.index("xinhua_edu") == keys.index("xinhua") + 1

    definition = SOURCE_BY_KEY["xinhua_edu"]
    assert definition.display_name == "新华网教育"
    assert not definition.epaper
    assert not definition.requires_accounts

    # 校验只按目录序排序已保存列表，不把新目录项补进去。
    assert validate_crawl_sources(["xinhua"]) == ["xinhua"]
    assert validate_crawl_sources(["xinhua_edu", "xinhua"]) == ["xinhua", "xinhua_edu"]
