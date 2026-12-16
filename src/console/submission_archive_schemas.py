from __future__ import annotations

from datetime import date
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from src.domain.report_type import (
    NewsReportType,
    SubmissionDocType as SubmissionReportType,
)


class ParseSubmissionReportRequest(BaseModel):
    pasted_text: str = Field(min_length=1)


class SubmissionItemInput(BaseModel):
    section: Optional[str] = None
    marker: Optional[str] = None
    order_index: int = Field(default=0, ge=0)
    title: str = Field(min_length=1)
    body: str = ""
    source: Optional[str] = None
    urls: list[str] = Field(default_factory=list)


class CreateSubmissionReportRequest(BaseModel):
    report_type: SubmissionReportType
    report_date: date
    compiled_date: date
    issue_no: Optional[str] = None
    title_line: Optional[str] = None
    pasted_text: str = Field(min_length=1)
    items: list[SubmissionItemInput] = Field(min_length=1)
    overwrite: bool = False


class LinkDecisionRequest(BaseModel):
    accepted: bool


class ManualLinkRequest(BaseModel):
    article_id: str = Field(min_length=1)


class UpdateSubmissionItemRequest(BaseModel):
    title: str = Field(min_length=1)
    body: str = ""
    source: Optional[str] = None
    urls: list[str] = Field(default_factory=list)


class PriorItemMatchDetail(BaseModel):
    prior_item_id: str
    title: str
    body: str
    source: Optional[str] = None
    report_type: NewsReportType
    report_date: date
    issue_no: Optional[str] = None
    similarity: float
    match_method: Literal["article", "title_hash", "vector"]


class PriorItemMatchesResponse(BaseModel):
    matches: list[PriorItemMatchDetail]


class PriorMatchDecisionRequest(BaseModel):
    decision: Optional[Literal["submitted", "not_submitted"]] = None


class PriorMatchSummary(BaseModel):
    status: Literal["submitted", "suspected", "dismissed"]
    decidable: bool
    decision: Optional[Literal["submitted", "not_submitted"]] = None
    # 无命中条目被人工确认为已报送时没有相似度可言
    top_similarity: Optional[float] = None
    count: int


class PriorMatchDecisionResponse(BaseModel):
    item_id: str
    # 撤销无命中条目的确认后摘要消失，此时返回 null
    prior_match: Optional[PriorMatchSummary] = None
    # 确认已报送时从命中的更早条目带回的原文回链（回链字段，同手动绑定接口）；
    # 没有带回时为 null
    link: Optional[dict[str, Any]] = None


__all__ = [
    "CreateSubmissionReportRequest",
    "LinkDecisionRequest",
    "ManualLinkRequest",
    "ParseSubmissionReportRequest",
    "PriorItemMatchDetail",
    "PriorItemMatchesResponse",
    "PriorMatchDecisionRequest",
    "PriorMatchDecisionResponse",
    "PriorMatchSummary",
    "SubmissionItemInput",
    "SubmissionReportType",
    "UpdateSubmissionItemRequest",
]
