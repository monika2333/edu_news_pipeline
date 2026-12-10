from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from src.domain.source_aliases import SourceAliasRules


LLM_STEPS = (
    "summary",
    "source",
    "sentiment",
    "scoring",
    "external_filter",
    "beijing_gate",
    "duplicate_review",
    "prompt_optimizer",
)
LLM_STEP_LABELS = {
    "summary": "摘要生成",
    "source": "来源识别",
    "sentiment": "情感判断",
    "scoring": "相关性评分",
    "external_filter": "重要性过滤",
    "beijing_gate": "京内判定",
    "duplicate_review": "查重复核",
    "prompt_optimizer": "提示词优化",
}
# 新增步骤在旧分区里缺失时的默认值。一次性导入（import-settings）的
# llm_models 由旧环境变量拼装，不会自动知道新步骤；这里补默认值让新部署
# 也能直接得到该步骤。已有生产库仍由迁移显式补上同一份默认值。
LLM_STEP_MISSING_DEFAULTS: dict[str, dict[str, Any]] = {
    "prompt_optimizer": {
        "model": None,
        "reasoning": True,
        "endpoint": None,
    },
}
API_STYLE_OPENROUTER = "openrouter"
API_STYLE_THINKING = "thinking"
LLM_API_STYLES = (API_STYLE_OPENROUTER, API_STYLE_THINKING)
ENDPOINT_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
LLM_API_KEY_ENV_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")
# 接入点默认模型与步骤模型名的长度上限一致（settings_schemas.ModelTestRequest）。
LLM_MODEL_NAME_MAX_LENGTH = 300
ENDPOINT_ITEM_FIELDS = frozenset(
    {
        "key",
        "label",
        "base_url",
        "api_key_env",
        "api_style",
        "temperature_override",
        "default_model",
    }
)


@dataclass(frozen=True)
class SourceDefinition:
    key: str
    display_name: str
    # 电子报来源（日报/周报的电子版）：不是按小时滚动更新，而是一天固定几轮
    # 抓「当前这一期」，因此不能进每小时来源列表，由独立的电子报任务统一抓取。
    epaper: bool = False
    requires_accounts: bool = False
    aliases: tuple[str, ...] = ()


SOURCE_CATALOG = (
    SourceDefinition("toutiao", "今日头条", requires_accounts=True),
    SourceDefinition("tencent", "腾讯新闻", requires_accounts=True, aliases=("qq",)),
    SourceDefinition("chinanews", "中新网"),
    SourceDefinition("chinanews_xj", "中新网新疆"),
    SourceDefinition("jyb", "中国教育报"),
    SourceDefinition("chinadaily", "中国日报", requires_accounts=True),
    SourceDefinition("gmw", "光明网"),
    SourceDefinition("qianlong", "千龙网", requires_accounts=True),
    # 显示名带「北京」与 xinhua_edu（新华网教育）区分；key 与稿件来源不变，
    # 落库 source 仍写「新华网」（SOURCE_NAME）。
    SourceDefinition("xinhua", "新华网北京"),
    # 新来源默认不在 crawl_sources 已保存列表里，需要在控制台设置页手动启用；
    # 有噪音时也可单独关闭，无需发版。
    SourceDefinition("xinhua_edu", "新华网教育"),
    SourceDefinition("stdaily", "科技日报"),
    SourceDefinition("bbtnews", "北京商报"),
    SourceDefinition("btime", "北京时间", requires_accounts=True),
    SourceDefinition("beijinghao", "北京号", requires_accounts=True),
    SourceDefinition("xinjinghao", "新京号", requires_accounts=True),
    SourceDefinition("bjrb", "北京日报", epaper=True, aliases=("beijingdaily",)),
    # 北京晚报与北京日报同属 bjrbdzb 数字报平台，站点前缀不同（/bjwb/）；
    # 默认不在 epaper_sources 种子里，部署后在设置页「电子报」手动打开。
    SourceDefinition("bjwb", "北京晚报", epaper=True, aliases=("beijingwanbao",)),
    # 北京日报客户端「看报」页的另外三份电子报，与北京晚报同一数字报平台
    # （http_bjd_epapers）。北京商报稿件来源与官网频道 bbtnews 同为「北京商报」。
    # 默认不启用，在设置页「电子报」打开。
    SourceDefinition("bjsb", "北京商报", epaper=True),
    SourceDefinition("bjqn", "北京青年报", epaper=True),
    SourceDefinition("fzxb", "北京城市副中心报", epaper=True),
    SourceDefinition(
        "ldwb",
        "劳动午报",
        epaper=True,
        aliases=("laodongwubao",),
    ),
    SourceDefinition("zgjsb", "中国教师报", epaper=True, aliases=("chinateacher",)),
    # 新京报电子报（epaper.bjnews.com.cn）；稿件来源与「新京号」同为「新京报」。
    # 默认不在 epaper_sources 种子里，部署后在设置页「电子报」手动打开。
    SourceDefinition("xjb", "新京报", epaper=True, aliases=("bjnews",)),
    # 21 经济网按「账号=栏目」管理；稿件落库来源固定为报名「21世纪经济报道」，
    # 因此显示名用站点名「21经济网」，与北京号（显示「北京号」、来源「北京日报」）同构。
    SourceDefinition("21jingji", "21经济网", requires_accounts=True),
)
SOURCE_BY_KEY = {item.key: item for item in SOURCE_CATALOG}
SOURCE_ALIASES = {
    alias: item.key
    for item in SOURCE_CATALOG
    for alias in item.aliases
}
ACCOUNT_SOURCES = tuple(
    item.key for item in SOURCE_CATALOG if item.requires_accounts
)
SETTING_SECTIONS = (
    "llm_endpoints",
    "llm_models",
    "crawl_sources",
    "epaper_sources",
    "score_keyword_bonuses",
    "score_exclusion_keywords",
    "education_keywords",
    "beijing_keywords",
    "source_aliases",
    "review_sort_keywords",
)
SCORE_BONUS_MIN = -100
SCORE_BONUS_MAX = 100
# 审阅页「自动排序」的固定分类桶。键同时是设置页与嵌入前端词表的类别名；
# 「其他」是兜底桶，不是可配置类别。
REVIEW_SORT_CATEGORIES = ("市教委", "中小学", "高校")
# 初始词表，源自原 review_tab_sort.js 的 CATEGORY_RULES（去掉其中重复的
# 「市教委」）。只用于迁移播种和页面回退值，日常修改走控制台设置页。
REVIEW_SORT_KEYWORD_DEFAULTS: dict[str, tuple[str, ...]] = {
    "市教委": (
        "市教委",
        "市教委教育工委",
        "教工委",
        "教育工委",
        "教育委员",
        "首都教育两委",
        "教育两委",
    ),
    "中小学": (
        "中小学",
        "小学",
        "初中",
        "高中",
        "义务教育",
        "基础教育",
        "幼儿园",
        "幼儿",
        "托育",
        "k12",
        "班主任",
        "青少年",
        "少儿",
        "少年",
    ),
    "高校": (
        "高校",
        "大学",
        "学院",
        "本科",
        "研究生",
        "硕士",
        "博士",
    ),
}


class BusinessConfigError(RuntimeError):
    """Raised when database-backed business configuration is missing or invalid."""


@dataclass(frozen=True)
class CrawlAccount:
    id: str
    source: str
    normalized_identifier: str
    original_input: str
    profile_url: str
    display_name: Optional[str]


@dataclass(frozen=True)
class LLMStepConfig:
    model: str
    reasoning: bool
    endpoint: Optional[str] = None


@dataclass(frozen=True)
class LLMEndpointConfig:
    key: str
    label: str
    base_url: str
    api_key_env: str
    api_style: str
    temperature_override: Optional[float]
    default_model: str


@dataclass(frozen=True)
class ScoreKeywordBonus:
    keyword: str
    bonus: int


@dataclass(frozen=True)
class BusinessConfig:
    llm_steps: Mapping[str, LLMStepConfig]
    crawl_sources: tuple[str, ...]
    accounts: Mapping[str, tuple[CrawlAccount, ...]]
    versions: Mapping[str, int]
    epaper_sources: tuple[str, ...] = ()
    llm_endpoints: Mapping[str, LLMEndpointConfig] = field(default_factory=dict)
    default_endpoint: str = ""
    score_keyword_bonuses: tuple[ScoreKeywordBonus, ...] = ()
    score_exclusion_keywords: tuple[str, ...] = ()
    education_keywords: tuple[str, ...] = ()
    beijing_keywords: tuple[str, ...] = ()
    source_aliases: "SourceAliasRules" = field(default_factory=lambda: SourceAliasRules())
    review_sort_keywords: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def model_for(self, step: str) -> str:
        return self.step_config(step).model

    def step_config(self, step: str) -> LLMStepConfig:
        try:
            return self.llm_steps[step]
        except KeyError as exc:
            raise BusinessConfigError(f"缺少模型配置步骤：{step}") from exc

    def score_bonus_rules(self) -> dict[str, int]:
        """Keyword→bonus rules in the order they were configured."""

        return {item.keyword: item.bonus for item in self.score_keyword_bonuses}

    def endpoint_by_key(self, key: Optional[str]) -> LLMEndpointConfig:
        resolved = key or self.default_endpoint
        if not resolved:
            raise BusinessConfigError(
                "未配置默认接入点：数据库缺少 llm_endpoints 分区或其内容为空"
            )
        try:
            return self.llm_endpoints[resolved]
        except KeyError as exc:
            raise BusinessConfigError(f"接入点不存在：{resolved}") from exc

    def endpoint_for_step(self, step: str) -> LLMEndpointConfig:
        return self.endpoint_by_key(self.step_config(step).endpoint)

    def resolved_endpoint_key(self, step: str) -> str:
        step_config = self.step_config(step)
        return step_config.endpoint or self.default_endpoint

    def with_crawl_sources(self, sources: Sequence[str]) -> "BusinessConfig":
        normalized = normalize_source_list(sources, allow_epaper=True)
        return replace(self, crawl_sources=tuple(normalized))

    def snapshot(self) -> dict[str, Any]:
        return {
            "llm_models": {
                step: {
                    "model": config.model,
                    "reasoning": config.reasoning,
                    "endpoint": self.resolved_endpoint_key(step),
                }
                for step, config in self.llm_steps.items()
            },
            "llm_endpoints": {
                item.key: {
                    "base_url": item.base_url,
                    "api_style": item.api_style,
                }
                for item in self.llm_endpoints.values()
            },
            "crawl_sources": list(self.crawl_sources),
            "epaper_sources": list(self.epaper_sources),
            "crawl_accounts": {
                source: [item.normalized_identifier for item in items]
                for source, items in self.accounts.items()
            },
            "score_keyword_bonuses": [
                {"keyword": item.keyword, "bonus": item.bonus}
                for item in self.score_keyword_bonuses
            ],
            "score_exclusion_keywords": list(self.score_exclusion_keywords),
            "education_keywords": list(self.education_keywords),
            "beijing_keywords": list(self.beijing_keywords),
            "source_aliases": {
                "suffixes": list(self.source_aliases.suffixes),
                "aliases": dict(self.source_aliases.aliases),
                "fallback_names": list(self.source_aliases.fallback_names),
            },
            "review_sort_keywords": {
                category: list(rules)
                for category, rules in self.review_sort_keywords.items()
            },
            "versions": dict(self.versions),
        }


_CURRENT_CONFIG: ContextVar[Optional[BusinessConfig]] = ContextVar(
    "business_config",
    default=None,
)


def normalize_source_key(value: str) -> str:
    key = str(value or "").strip().lower()
    return SOURCE_ALIASES.get(key, key)


def normalize_source_list(
    values: Sequence[str],
    *,
    allow_epaper: bool,
) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        key = normalize_source_key(raw)
        if not key:
            raise ValueError("来源不能为空")
        definition = SOURCE_BY_KEY.get(key)
        if definition is None:
            raise ValueError(f"未知来源：{raw}")
        if definition.epaper and not allow_epaper:
            raise ValueError(f"{raw} 是电子报来源，只能由电子报任务抓取，不能加入每小时来源")
        if key in seen:
            raise ValueError(f"来源重复：{raw}")
        seen.add(key)
        normalized.append(key)
    if not normalized:
        raise ValueError("抓取来源列表不能为空")
    return normalized


def _catalog_order(keys: Sequence[str]) -> list[str]:
    catalog_index = {
        definition.key: index
        for index, definition in enumerate(SOURCE_CATALOG)
    }
    return sorted(keys, key=catalog_index.__getitem__)


def validate_llm_models(value: Any) -> dict[str, Any]:
    """校验 llm_models 分区（新结构：无顶层 default，模型归各接入点）。

    步骤字段的合法组合：
    - endpoint 与 model 都为 null：跟随默认接入点，用它的 default_model；
    - endpoint 非空、model 为 null：用该接入点的 default_model；
    - endpoint 与 model 都非空：用该接入点跑填写的模型；
    - endpoint 为 null 而 model 非空：拒绝——模型名只在某个服务商处有效，
      不固定接入点的话，以后切换默认接入点时这一步会拿着别家格式的模型名调用。
    """

    if not isinstance(value, Mapping):
        raise ValueError("llm_models 必须是对象")
    unexpected = set(value) - {"steps"}
    if unexpected:
        raise ValueError(f"llm_models 含未知字段：{', '.join(sorted(unexpected))}")
    steps = value.get("steps")
    if not isinstance(steps, Mapping):
        raise ValueError("llm_models.steps 必须是对象")
    missing = [step for step in LLM_STEPS if step not in steps]
    missing_required = [
        step for step in missing if step not in LLM_STEP_MISSING_DEFAULTS
    ]
    extra = sorted(set(steps) - set(LLM_STEPS))
    if missing_required:
        raise ValueError(f"llm_models.steps 缺少：{', '.join(missing_required)}")
    if extra:
        raise ValueError(f"llm_models.steps 含未知步骤：{', '.join(extra)}")
    normalized_steps: dict[str, dict[str, Any]] = {}
    for step in LLM_STEPS:
        step_value = steps.get(step)
        if step_value is None:
            step_value = LLM_STEP_MISSING_DEFAULTS[step]
        if not isinstance(step_value, Mapping):
            raise ValueError(f"llm_models.steps.{step} 必须是对象")
        unexpected_step_fields = set(step_value) - {"model", "reasoning", "endpoint"}
        if unexpected_step_fields:
            fields = ", ".join(sorted(unexpected_step_fields))
            raise ValueError(f"llm_models.steps.{step} 含未知字段：{fields}")
        if "model" not in step_value:
            raise ValueError(f"llm_models.steps.{step} 缺少 model")
        if "reasoning" not in step_value:
            raise ValueError(f"llm_models.steps.{step} 缺少 reasoning")
        model = step_value["model"]
        if model is None:
            normalized_model = None
        elif isinstance(model, str) and model.strip():
            normalized_model = model.strip()
        else:
            raise ValueError(f"llm_models.steps.{step}.model 必须是模型名或 null")
        reasoning = step_value["reasoning"]
        if not isinstance(reasoning, bool):
            raise ValueError(f"llm_models.steps.{step}.reasoning 必须是布尔值")
        raw_endpoint = step_value.get("endpoint")
        if raw_endpoint is None:
            endpoint: Optional[str] = None
        elif isinstance(raw_endpoint, str) and raw_endpoint.strip():
            endpoint = raw_endpoint.strip()
        else:
            raise ValueError(f"llm_models.steps.{step}.endpoint 必须是接入点 key 或 null")
        if endpoint is None and normalized_model is not None:
            raise ValueError(
                f"{LLM_STEP_LABELS[step]}（llm_models.steps.{step}）填了模型但未指定接入点："
                "模型名与接入点服务商绑定，请为该步骤选择接入点，"
                "或清空模型改用所选接入点的默认模型"
            )
        normalized_steps[step] = {
            "model": normalized_model,
            "reasoning": reasoning,
            "endpoint": endpoint,
        }
    return {"steps": normalized_steps}


def endpoint_host_allowed(base_url: str, *, allowed_hosts: Sequence[str]) -> bool:
    """接入点地址的主机是否在白名单内（小写化、精确匹配，与请求侧判定一致）。"""

    host = (urlsplit(base_url).hostname or "").strip().lower()
    if not host:
        return False
    allowed = {item.strip().lower() for item in allowed_hosts if item and item.strip()}
    return host in allowed


def validate_endpoint_base_url(
    value: Any,
    *,
    allowed_hosts: Sequence[str],
    require_host_allowed: bool = True,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("base_url 必须是非空字符串")
    normalized = value.strip().rstrip("/")
    if not normalized:
        raise ValueError("base_url 必须是非空字符串")
    parts = urlsplit(normalized)
    if parts.scheme != "https":
        raise ValueError("base_url 必须使用 https")
    if parts.query or parts.fragment:
        raise ValueError("base_url 不能携带 query 或 fragment")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("base_url 缺少主机名")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("base_url 端口无效") from exc
    if port is not None and port != 443:
        raise ValueError("base_url 只允许省略端口或使用 443 端口")
    if require_host_allowed:
        allowed = {
            item.strip().lower() for item in allowed_hosts if item and item.strip()
        }
        if host not in allowed:
            raise ValueError(
                f"base_url 主机 {host} 不在允许列表内：请在服务器 .env.local 的 "
                "LLM_ALLOWED_HOSTS 里追加该域名（不用重复写默认的），再重新保存"
            )
    return normalized


def validate_llm_endpoints(
    value: Any,
    *,
    require_host_allowed: bool = True,
) -> dict[str, Any]:
    """校验 llm_endpoints 分区。

    ``require_host_allowed=False`` 只做结构校验，不因主机不在白名单而失败：
    读取已保存配置的路径（设置页负载、保存 llm_models 时解析旧接入点、
    流水线加载）都走这个形态——白名单收紧后库里可能留着指向白名单外域名
    的接入点，读路径必须照常工作，把问题标出来让用户在控制台修，而不是
    把设置页和整条流水线一起卡死。保存 llm_endpoints（默认 True）仍要求
    待保存的每个接入点都在白名单内。
    """
    from src.config import get_settings

    if not isinstance(value, Mapping):
        raise ValueError("llm_endpoints 必须是对象")
    unexpected = set(value) - {"default", "items"}
    if unexpected:
        raise ValueError(f"llm_endpoints 含未知字段：{', '.join(sorted(unexpected))}")
    items = value.get("items")
    if not isinstance(items, list):
        raise ValueError("llm_endpoints.items 必须是数组")
    if not 1 <= len(items) <= 10:
        raise ValueError("llm_endpoints.items 数量必须在 1 到 10 之间")
    allowed_hosts = get_settings().llm_allowed_hosts
    normalized_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for index, item in enumerate(items):
        prefix = f"llm_endpoints.items[{index}]"
        if not isinstance(item, Mapping):
            raise ValueError(f"{prefix} 必须是对象")
        unexpected_fields = set(item) - ENDPOINT_ITEM_FIELDS
        if unexpected_fields:
            fields = ", ".join(sorted(unexpected_fields))
            raise ValueError(f"{prefix} 含未知字段：{fields}")
        key = item.get("key")
        if not isinstance(key, str) or not ENDPOINT_KEY_PATTERN.fullmatch(key):
            raise ValueError(
                f"{prefix}.key 只能是小写字母开头的 1-32 位小写字母、数字、连字符或下划线"
            )
        if key in seen_keys:
            raise ValueError(f"{prefix} key 重复：{key}")
        seen_keys.add(key)
        label = item.get("label")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 40:
            raise ValueError(f"{prefix}.label 必须是 1-40 字符")
        base_url = validate_endpoint_base_url(
            item.get("base_url"),
            allowed_hosts=allowed_hosts,
            require_host_allowed=require_host_allowed,
        )
        api_key_env = item.get("api_key_env")
        if not isinstance(api_key_env, str) or not LLM_API_KEY_ENV_PATTERN.fullmatch(
            api_key_env
        ):
            raise ValueError(
                f"{prefix}.api_key_env 必须是以 _API_KEY 结尾的环境变量名，"
                "防止误指向其他敏感变量"
            )
        api_style = item.get("api_style")
        if api_style not in LLM_API_STYLES:
            raise ValueError(f"{prefix}.api_style 必须是 openrouter 或 thinking")
        raw_default_model = item.get("default_model")
        if not isinstance(raw_default_model, str) or not raw_default_model.strip():
            raise ValueError(f"{prefix}.default_model 必须是非空模型名")
        default_model = raw_default_model.strip()
        if len(default_model) > LLM_MODEL_NAME_MAX_LENGTH:
            raise ValueError(
                f"{prefix}.default_model 长度不能超过 {LLM_MODEL_NAME_MAX_LENGTH} 字符"
            )
        temperature = item.get("temperature_override")
        if temperature is not None:
            if isinstance(temperature, bool) or not isinstance(
                temperature, (int, float)
            ):
                raise ValueError(f"{prefix}.temperature_override 必须是 null 或 0-2 的数值")
            if not 0 <= float(temperature) <= 2:
                raise ValueError(f"{prefix}.temperature_override 取值必须在 0 到 2 之间")
        normalized_items.append(
            {
                "key": key,
                "label": label.strip(),
                "base_url": base_url,
                "api_key_env": api_key_env,
                "api_style": api_style,
                "temperature_override": temperature,
                "default_model": default_model,
            }
        )
    default = value.get("default")
    if not isinstance(default, str) or default not in seen_keys:
        raise ValueError("llm_endpoints.default 必须指向 items 中已存在的 key")
    return {"default": default, "items": normalized_items}


def validate_crawl_sources(value: Any, *, allow_epaper: bool = False) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("crawl_sources 必须是有序列表")
    normalized = normalize_source_list(
        [str(item) for item in value],
        allow_epaper=allow_epaper,
    )
    return _catalog_order(normalized)


def validate_epaper_sources(value: Any) -> list[str]:
    """电子报启用列表：只接受电子报来源，且允许为空。

    空列表是合法状态（全部关闭），与 ``crawl_sources`` 的「不能为空」不同：
    每小时来源是主流水线的固定输入，关空会静默停掉抓取；电子报只是补充来源，
    用户可以随时全部关掉、以后再打开。
    """

    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("epaper_sources 必须是有序列表")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in value:
        key = normalize_source_key(str(raw))
        if not key:
            raise ValueError("来源不能为空")
        definition = SOURCE_BY_KEY.get(key)
        if definition is None:
            raise ValueError(f"未知来源：{raw}")
        if not definition.epaper:
            raise ValueError(f"{raw} 不是电子报来源，不能加入电子报任务")
        if key in seen:
            raise ValueError(f"来源重复：{raw}")
        seen.add(key)
        normalized.append(key)
    return _catalog_order(normalized)


def validate_score_keyword_bonuses(value: Any) -> list[dict[str, Any]]:
    """Validate the ordered keyword-bonus list.

    Stored as a list (not an object) because jsonb does not preserve object
    key order, and both the settings page and ``matched_rules`` depend on the
    configured order.
    """

    if not isinstance(value, list):
        raise ValueError(
            "score_keyword_bonuses 必须是有序数组，不能存为 JSON 对象"
            "（jsonb 不保留对象键顺序）"
        )
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise ValueError(f"score_keyword_bonuses[{index}] 必须是对象")
        unexpected = set(item) - {"keyword", "bonus"}
        if unexpected:
            fields = ", ".join(sorted(str(field) for field in unexpected))
            raise ValueError(f"score_keyword_bonuses[{index}] 含未知字段：{fields}")
        keyword = item.get("keyword")
        if not isinstance(keyword, str) or not keyword.strip():
            raise ValueError(f"score_keyword_bonuses[{index}].keyword 不能为空")
        bonus = item.get("bonus")
        if isinstance(bonus, bool) or not isinstance(bonus, int):
            raise ValueError(
                f"score_keyword_bonuses[{index}].bonus 必须是整数，布尔值不算"
            )
        if not SCORE_BONUS_MIN <= bonus <= SCORE_BONUS_MAX:
            raise ValueError(
                f"score_keyword_bonuses[{index}].bonus 取值必须在 "
                f"{SCORE_BONUS_MIN} 到 {SCORE_BONUS_MAX} 之间"
            )
        keyword = keyword.strip()
        if keyword in seen:
            raise ValueError(f"score_keyword_bonuses 关键词重复：{keyword}")
        seen.add(keyword)
        normalized.append({"keyword": keyword, "bonus": bonus})
    return normalized


def validate_score_exclusion_keywords(value: Any) -> list[str]:
    """Validate the ordered keyword exclusion list.

    An empty list is legal (exclude nothing); the order is preserved because
    it decides which exclusion rule is recorded first in ``excluded_rules``.
    Duplicates are rejected after trimming so the same substring is not
    configured twice.
    """

    if not isinstance(value, list):
        raise ValueError(
            "score_exclusion_keywords 必须是有序数组，不能存为 JSON 对象"
            "（jsonb 不保留对象键顺序）"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(f"score_exclusion_keywords[{index}] 必须是字符串")
        keyword = item.strip()
        if not keyword:
            raise ValueError(f"score_exclusion_keywords[{index}] 不能为空")
        if keyword in seen:
            raise ValueError(f"score_exclusion_keywords 关键词重复：{keyword}")
        seen.add(keyword)
        normalized.append(keyword)
    return normalized


def validate_keyword_list(value: Any, *, label: str) -> list[str]:
    """Normalize a keyword list; reject it when nothing survives.

    An empty list would silently flip behavior at the consumer: education
    keywords gate the crawl (empty = admit everything), Beijing keywords
    drive local routing (empty = classify everything as outside Beijing).
    """

    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"{label} 必须是字符串列表")
    normalized: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, str):
            raise ValueError(f"{label}[{index}] 必须是字符串")
        token = raw.strip()
        if not token:
            continue
        if token in seen:
            continue
        seen.add(token)
        normalized.append(token)
    if not normalized:
        raise ValueError(
            f"{label} 规范化后不能为空：空词表会静默改变线上筛选行为"
        )
    return normalized


def validate_education_keywords(value: Any) -> list[str]:
    return validate_keyword_list(value, label="education_keywords")


def validate_beijing_keywords(value: Any) -> list[str]:
    return validate_keyword_list(value, label="beijing_keywords")


def validate_source_aliases(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("source_aliases 必须是对象")
    unexpected = set(value) - {"suffixes", "aliases", "fallback_names"}
    if unexpected:
        raise ValueError(f"source_aliases 含未知字段：{', '.join(sorted(unexpected))}")
    suffixes = value.get("suffixes")
    aliases = value.get("aliases")
    if not isinstance(suffixes, list):
        raise ValueError("source_aliases.suffixes 必须是有序列表（剥离顺序有意义）")
    if not isinstance(aliases, Mapping):
        raise ValueError("source_aliases.aliases 必须是对象")
    # fallback_names 是回退名单：线上已有配置行不含该字段，缺失按空名单处理，
    # 校验结果始终包含该字段（运行快照因此也能还原当轮实际名单）。
    fallback_names = value.get("fallback_names", [])
    if not isinstance(fallback_names, list):
        raise ValueError("source_aliases.fallback_names 必须是有序列表")
    normalized_suffixes: list[str] = []
    for index, suffix in enumerate(suffixes):
        if not isinstance(suffix, str) or not suffix:
            raise ValueError(f"source_aliases.suffixes[{index}] 必须是非空字符串")
        normalized_suffixes.append(suffix)
    normalized_aliases: dict[str, str] = {}
    for key, target in aliases.items():
        if not isinstance(key, str) or not key:
            raise ValueError("source_aliases.aliases 的键必须是非空字符串")
        if not isinstance(target, str) or not target:
            raise ValueError(f"source_aliases.aliases[{key}] 的值必须是非空字符串")
        normalized_aliases[key] = target
    normalized_fallback_names: list[str] = []
    for index, name in enumerate(fallback_names):
        if not isinstance(name, str):
            raise ValueError(f"source_aliases.fallback_names[{index}] 必须是字符串")
        stripped = name.strip()
        if not stripped:
            raise ValueError(f"source_aliases.fallback_names[{index}] 不能为空")
        normalized_fallback_names.append(stripped)
    return {
        "suffixes": normalized_suffixes,
        "aliases": normalized_aliases,
        "fallback_names": normalized_fallback_names,
    }


def resolve_source_aliases(value: Any) -> SourceAliasRules:
    normalized = validate_source_aliases(value)
    return SourceAliasRules(
        suffixes=tuple(normalized["suffixes"]),
        aliases=dict(normalized["aliases"]),
        fallback_names=tuple(normalized["fallback_names"]),
    )


def validate_review_sort_keywords(value: Any) -> dict[str, list[str]]:
    """Validate the review-page auto-sort category keyword rules.

    键固定为三个展示类别（「其他」是兜底桶，不配置）；值是关键词列表，
    允许留空——某类留空只意味着该类什么都匹配不到。查重按 toLowerCase 后的
    词进行：前端匹配对大小写不敏感，"K12" 与 "k12" 语义相同。跨类别重复
    直接拒绝：分类按固定优先级首个命中即归类，低优先级类别里的重复词
    永远不生效，属于死配置。
    """

    if not isinstance(value, Mapping):
        raise ValueError("review_sort_keywords 必须是对象")
    unexpected = sorted(str(key) for key in value if key not in REVIEW_SORT_CATEGORIES)
    if unexpected:
        raise ValueError(
            f"review_sort_keywords 含未知类别：{', '.join(unexpected)}"
        )
    missing = [category for category in REVIEW_SORT_CATEGORIES if category not in value]
    if missing:
        raise ValueError(f"review_sort_keywords 缺少类别：{'、'.join(missing)}")
    owner: dict[str, str] = {}
    normalized: dict[str, list[str]] = {}
    for category in REVIEW_SORT_CATEGORIES:
        items = value[category]
        if not isinstance(items, list):
            raise ValueError(f"review_sort_keywords.{category} 必须是有序数组")
        words: list[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"review_sort_keywords.{category}[{index}] 不能为空"
                )
            word = item.strip()
            lowered = word.lower()
            if lowered in {candidate.lower() for candidate in words}:
                raise ValueError(f"review_sort_keywords.{category} 关键词重复：{word}")
            previous = owner.get(lowered)
            if previous is not None:
                raise ValueError(
                    f"关键词「{word}」同时出现在 {previous} 和 {category}："
                    "分类按优先级首个命中，低优先级里的重复词不会生效，请只保留一处"
                )
            owner[lowered] = category
            words.append(word)
        normalized[category] = words
    return normalized


def resolve_review_sort_keywords(value: Any | None) -> dict[str, list[str]]:
    """Validated rules for the review page, falling back to seeded defaults.

    供审阅页渲染路径使用：分区行缺失（迁移未执行）或内容损坏时回退默认
    词表。排序只是展示层功能，不能因它阻断整个页面。
    """

    if value is not None:
        try:
            return validate_review_sort_keywords(value)
        except ValueError as exc:
            logging.getLogger(__name__).warning(
                "review_sort_keywords 分区无效，审阅页回退默认词表：%s", exc
            )
    return {
        category: list(rules)
        for category, rules in REVIEW_SORT_KEYWORD_DEFAULTS.items()
    }


SECTION_VALIDATORS = {
    "llm_endpoints": validate_llm_endpoints,
    "llm_models": validate_llm_models,
    "crawl_sources": validate_crawl_sources,
    "epaper_sources": validate_epaper_sources,
    "score_keyword_bonuses": validate_score_keyword_bonuses,
    "score_exclusion_keywords": validate_score_exclusion_keywords,
    "education_keywords": validate_education_keywords,
    "beijing_keywords": validate_beijing_keywords,
    "source_aliases": validate_source_aliases,
    "review_sort_keywords": validate_review_sort_keywords,
}


def validate_section(section: str, value: Any) -> Any:
    validator = SECTION_VALIDATORS.get(section)
    if validator is None:
        raise ValueError(f"未知配置分区：{section}")
    return validator(value)


def resolve_llm_steps(
    value: Mapping[str, Any],
    *,
    endpoints: Mapping[str, LLMEndpointConfig],
    default_endpoint: str,
) -> dict[str, LLMStepConfig]:
    """按「所选接入点 + 步骤填写」解析每一步最终使用的模型。

    模型 = 步骤的 model，为 null 时取第 1 步所得接入点的 default_model；
    接入点 = 步骤的 endpoint，为 null 时取 default_endpoint。解析后
    LLMStepConfig.model 始终是具体模型名，endpoint 保留步骤原始选择
    （null 表示跟随默认接入点，见 resolved_endpoint_key）。
    """

    normalized = validate_llm_models(value)
    resolved: dict[str, LLMStepConfig] = {}
    for step in LLM_STEPS:
        step_value = normalized["steps"][step]
        endpoint_key = step_value["endpoint"] or default_endpoint
        endpoint = endpoints.get(endpoint_key)
        if endpoint is None:
            raise ValueError(
                f"{LLM_STEP_LABELS[step]}引用了不存在的接入点：{endpoint_key}"
            )
        resolved[step] = LLMStepConfig(
            model=step_value["model"] or endpoint.default_model,
            reasoning=step_value["reasoning"],
            endpoint=step_value["endpoint"],
        )
    return resolved


def resolve_llm_endpoints(
    value: Mapping[str, Any],
    *,
    require_host_allowed: bool = True,
) -> tuple[dict[str, LLMEndpointConfig], str]:
    normalized = validate_llm_endpoints(value, require_host_allowed=require_host_allowed)
    items = {
        item["key"]: LLMEndpointConfig(
            key=item["key"],
            label=item["label"],
            base_url=item["base_url"],
            api_key_env=item["api_key_env"],
            api_style=item["api_style"],
            temperature_override=item["temperature_override"],
            default_model=item["default_model"],
        )
        for item in normalized["items"]
    }
    return items, normalized["default"]


def resolve_models(
    value: Mapping[str, Any],
    *,
    endpoints: Mapping[str, LLMEndpointConfig],
    default_endpoint: str,
) -> dict[str, str]:
    return {
        step: config.model
        for step, config in resolve_llm_steps(
            value,
            endpoints=endpoints,
            default_endpoint=default_endpoint,
        ).items()
    }


def _check_blocked_endpoints_for_pipeline(
    llm_endpoints: Mapping[str, LLMEndpointConfig],
    *,
    default_endpoint: str,
    resolved_steps: Mapping[str, LLMStepConfig],
) -> None:
    """流水线加载时的白名单检查：失败半径按「是否有步骤在用」收窄。

    被任一步骤实际使用（显式选择或跟随默认）的接入点不在白名单内 → 加载
    失败，该步骤必然跑不通，必须让配置问题立刻暴露；没有步骤在用的接入点
    出了问题只记警告，不影响整条流水线——用户可能正打算在控制台把它改掉
    或删掉。白名单只在这里做加载期检查；真正发请求前的拦截在传输层
    （post_chat_completion），无论走哪条路径都不会向白名单外的主机发请求。
    """

    from src.config import get_settings

    allowed_hosts = get_settings().llm_allowed_hosts
    used_keys = {
        resolved_steps[step].endpoint or default_endpoint for step in LLM_STEPS
    }
    blocked_used: list[str] = []
    blocked_unused: list[str] = []
    for key, item in llm_endpoints.items():
        if endpoint_host_allowed(item.base_url, allowed_hosts=allowed_hosts):
            continue
        host = (urlsplit(item.base_url).hostname or "").lower()
        summary = f"「{item.label}」（{key}，域名 {host}）"
        if key in used_keys:
            referencing = "、".join(
                LLM_STEP_LABELS[step]
                for step in LLM_STEPS
                if (resolved_steps[step].endpoint or default_endpoint) == key
            )
            blocked_used.append(f"{summary}正被步骤 {referencing} 使用")
        else:
            blocked_unused.append(summary)
    if blocked_used:
        raise BusinessConfigError(
            "数据库业务配置无效：接入点不在 LLM_ALLOWED_HOSTS 白名单内，"
            "且正被流水线步骤使用：" + "；".join(blocked_used)
            + "。请在服务器 .env.local 的 LLM_ALLOWED_HOSTS 里追加对应域名，"
            "或修改、删除这些接入点"
        )
    if blocked_unused:
        logging.getLogger(__name__).warning(
            "接入点不在 LLM_ALLOWED_HOSTS 白名单内（当前没有步骤在用，不影响本轮流水线）："
            + "；".join(blocked_unused)
        )


def load_business_config(adapter: Optional[Any] = None) -> BusinessConfig:
    if adapter is None:
        from src.adapters.db_postgres_core import get_adapter

        adapter = get_adapter()
    rows = adapter.app_config.fetch_settings()
    indexed = {str(row["section"]): row for row in rows}
    missing = [section for section in SETTING_SECTIONS if section not in indexed]
    if missing:
        raise BusinessConfigError(f"数据库缺少业务配置分区：{', '.join(missing)}")
    try:
        llm_value = validate_llm_models(indexed["llm_models"]["value"])
        # 只做结构校验：白名单检查在下面单独做，失败半径按「是否有步骤在用」收窄
        llm_endpoints, default_endpoint = resolve_llm_endpoints(
            indexed["llm_endpoints"]["value"],
            require_host_allowed=False,
        )
        sources = validate_crawl_sources(indexed["crawl_sources"]["value"])
        epaper_sources = validate_epaper_sources(
            indexed["epaper_sources"]["value"]
        )
        bonuses = validate_score_keyword_bonuses(
            indexed["score_keyword_bonuses"]["value"]
        )
        exclusion_keywords = validate_score_exclusion_keywords(
            indexed["score_exclusion_keywords"]["value"]
        )
        education_keywords = validate_education_keywords(
            indexed["education_keywords"]["value"]
        )
        beijing_keywords = validate_beijing_keywords(
            indexed["beijing_keywords"]["value"]
        )
        source_aliases = resolve_source_aliases(indexed["source_aliases"]["value"])
        review_sort_keywords = validate_review_sort_keywords(
            indexed["review_sort_keywords"]["value"]
        )
    except ValueError as exc:
        raise BusinessConfigError(f"数据库业务配置无效：{exc}") from exc
    endpoint_keys = set(llm_endpoints)
    for step in LLM_STEPS:
        endpoint_ref = llm_value["steps"][step]["endpoint"]
        if endpoint_ref is not None and endpoint_ref not in endpoint_keys:
            raise BusinessConfigError(
                f"数据库业务配置无效：{LLM_STEP_LABELS[step]}引用了不存在的接入点：{endpoint_ref}"
            )
    resolved_steps = resolve_llm_steps(
        llm_value,
        endpoints=llm_endpoints,
        default_endpoint=default_endpoint,
    )
    _check_blocked_endpoints_for_pipeline(
        llm_endpoints,
        default_endpoint=default_endpoint,
        resolved_steps=resolved_steps,
    )

    account_rows = adapter.app_config.fetch_enabled_accounts()
    accounts: dict[str, list[CrawlAccount]] = {
        source: [] for source in ACCOUNT_SOURCES
    }
    for row in account_rows:
        source = str(row["source"])
        if source not in accounts:
            continue
        accounts[source].append(
            CrawlAccount(
                id=str(row["id"]),
                source=source,
                normalized_identifier=str(row["normalized_identifier"]),
                original_input=str(row["original_input"]),
                profile_url=str(row["profile_url"]),
                display_name=row.get("display_name"),
            )
        )
    return BusinessConfig(
        llm_steps=resolved_steps,
        crawl_sources=tuple(sources),
        epaper_sources=tuple(epaper_sources),
        accounts={key: tuple(items) for key, items in accounts.items()},
        versions={
            section: int(indexed[section]["version"])
            for section in SETTING_SECTIONS
        },
        llm_endpoints=llm_endpoints,
        default_endpoint=default_endpoint,
        score_keyword_bonuses=tuple(
            ScoreKeywordBonus(keyword=item["keyword"], bonus=item["bonus"])
            for item in bonuses
        ),
        score_exclusion_keywords=tuple(exclusion_keywords),
        education_keywords=tuple(education_keywords),
        beijing_keywords=tuple(beijing_keywords),
        source_aliases=source_aliases,
        review_sort_keywords={
            category: tuple(words)
            for category, words in review_sort_keywords.items()
        },
    )


def get_business_config() -> BusinessConfig:
    current = _CURRENT_CONFIG.get()
    return current if current is not None else load_business_config()


def get_model_for_step(step: str) -> str:
    return get_business_config().model_for(step)


def get_llm_step_config(step: str) -> LLMStepConfig:
    return get_business_config().step_config(step)


@contextmanager
def business_config_context(config: BusinessConfig) -> Iterator[BusinessConfig]:
    token = _CURRENT_CONFIG.set(config)
    try:
        yield config
    finally:
        _CURRENT_CONFIG.reset(token)


LEGACY_ENV_KEYS = (
    "CRAWL_SOURCES",
    "LLM_API_BASE_URL",
    "LLM_MODEL",
    "LLM_SUMMARY_MODEL",
    "LLM_SOURCE_MODEL",
    "LLM_SENTIMENT_MODEL",
    "LLM_SCORING_MODEL",
    "LLM_EXTERNAL_FILTER_MODEL",
    "LLM_BEIJING_GATE_MODEL",
    "LLM_DUPLICATE_REVIEW_MODEL",
    "LLM_REASONING_ENABLED",
    "LLM_SUMMARY_REASONING_ENABLED",
    "LLM_SOURCE_REASONING_ENABLED",
    "LLM_SENTIMENT_REASONING_ENABLED",
    "TOUTIAO_AUTHORS_PATH",
    "TENCENT_AUTHORS_PATH",
    "BTIME_UIDS_PATH",
    "BEIJINGHAO_COLUMNS_PATH",
    "KEYWORDS_PATH",
    "BEIJING_KEYWORDS_PATH",
    "SOURCE_ALIASES_PATH",
    "SCORE_KEYWORD_BONUSES",
    "SCORE_KEYWORD_BONUSES_PATH",
)
LEGACY_CONFIG_FILES = (
    Path("config/toutiao_author.txt"),
    Path("config/qq_author.txt"),
    Path("config/btime_author.txt"),
    Path("config/beijinghao_author.txt"),
    Path("newsqq_crawl/qq_author.txt"),
    Path("config/education_keywords.txt"),
    Path("config/beijing_keywords.txt"),
    Path("config/source_aliases.json"),
    Path("config/score_keyword_bonuses.json"),
)


def warn_legacy_config(*, root: Optional[Path] = None) -> list[str]:
    from src.config import load_environment

    load_environment()
    repository_root = root or Path(__file__).resolve().parents[1]
    warnings: list[str] = []
    for key in LEGACY_ENV_KEYS:
        if os.getenv(key) is not None:
            warnings.append(f"旧配置 {key} 已不再生效，请在控制台设置页修改")
    for relative_path in LEGACY_CONFIG_FILES:
        path = repository_root / relative_path
        if path.exists():
            warnings.append(f"旧配置文件 {relative_path.as_posix()} 已不再生效，请在控制台设置页修改")
    for message in warnings:
        logging.getLogger(__name__).warning(message)
    return warnings


__all__ = [
    "ACCOUNT_SOURCES",
    "API_STYLE_OPENROUTER",
    "API_STYLE_THINKING",
    "BusinessConfig",
    "BusinessConfigError",
    "CrawlAccount",
    "ENDPOINT_KEY_PATTERN",
    "ENDPOINT_ITEM_FIELDS",
    "endpoint_host_allowed",
    "LEGACY_CONFIG_FILES",
    "LEGACY_ENV_KEYS",
    "LLMStepConfig",
    "LLMEndpointConfig",
    "LLM_API_KEY_ENV_PATTERN",
    "LLM_API_STYLES",
    "LLM_STEPS",
    "LLM_STEP_LABELS",
    "LLM_STEP_MISSING_DEFAULTS",
    "REVIEW_SORT_CATEGORIES",
    "REVIEW_SORT_KEYWORD_DEFAULTS",
    "SCORE_BONUS_MAX",
    "SCORE_BONUS_MIN",
    "ScoreKeywordBonus",
    "SECTION_VALIDATORS",
    "SETTING_SECTIONS",
    "SOURCE_ALIASES",
    "SOURCE_BY_KEY",
    "SOURCE_CATALOG",
    "business_config_context",
    "get_business_config",
    "get_llm_step_config",
    "get_model_for_step",
    "load_business_config",
    "normalize_source_key",
    "normalize_source_list",
    "resolve_llm_endpoints",
    "resolve_models",
    "resolve_llm_steps",
    "resolve_review_sort_keywords",
    "resolve_source_aliases",
    "validate_beijing_keywords",
    "validate_crawl_sources",
    "validate_education_keywords",
    "validate_endpoint_base_url",
    "validate_epaper_sources",
    "validate_keyword_list",
    "validate_llm_endpoints",
    "validate_llm_models",
    "validate_review_sort_keywords",
    "validate_score_exclusion_keywords",
    "validate_score_keyword_bonuses",
    "validate_section",
    "validate_source_aliases",
    "warn_legacy_config",
]
