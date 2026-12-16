from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np

import pytest

from src.workers import submission_archive_processing


def test_launch_submission_report_processing_uses_child_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakeProcess:
        pid = 4321

    def fake_popen(
        command: list[str],
        **kwargs: Any,
    ) -> FakeProcess:
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(
        submission_archive_processing.subprocess,
        "Popen",
        fake_popen,
    )

    pid = submission_archive_processing.launch_submission_report_processing(
        "report-id"
    )

    assert pid == 4321
    assert captured["command"][-2:] == [
        "src.workers.submission_archive_processing",
        "report-id",
    ]
    assert captured["kwargs"]["cwd"] == (
        submission_archive_processing._REPO_ROOT
    )


def test_process_submission_report_links_then_checks_prior_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {
        "matched": 3,
        "pending": 3,
        "unmatched": 4,
    }
    monkeypatch.setattr(
        submission_archive_processing,
        "process_report_links",
        lambda report_id: expected,
    )
    prior_calls: list[str] = []
    monkeypatch.setattr(
        submission_archive_processing,
        "process_report_prior_matches",
        lambda report_id: prior_calls.append(report_id),
    )

    result = submission_archive_processing.process_submission_report(
        "report-id"
    )

    assert result == expected
    assert prior_calls == ["report-id"]
    assert "embedded" not in result


def test_title_hash_match_does_not_require_vectors() -> None:
    matches, counts = submission_archive_processing._build_prior_item_matches(
        [
            {
                "id": "feedback-item",
                "article_id": None,
                "norm_title_hash": "same-hash",
                "embedding": None,
                "embedding_model": None,
            }
        ],
        [
            {
                "id": "prior-item",
                "article_id": None,
                "norm_title_hash": "same-hash",
                "embedding": None,
                "embedding_model": None,
            }
        ],
        threshold=0.90,
    )

    assert matches == [
        {
            "item_id": "feedback-item",
            "prior_item_id": "prior-item",
            "similarity": 1.0,
            "match_method": "title_hash",
        }
    ]
    assert counts == {"article": 0, "title_hash": 1, "vector": 0}


def test_article_match_has_priority_and_all_prior_hits_are_recorded() -> None:
    item = {
        "id": "feedback-item",
        "article_id": "article-1",
        "norm_title_hash": "same-hash",
        "embedding": None,
        "embedding_model": None,
    }
    candidates = [
        {
            "id": f"prior-{index}",
            "article_id": "article-1",
            "norm_title_hash": "same-hash",
            "embedding": None,
            "embedding_model": None,
        }
        for index in range(2)
    ]

    matches, counts = submission_archive_processing._build_prior_item_matches(
        [item],
        candidates,
        threshold=0.90,
    )

    assert len(matches) == 2
    assert {match["match_method"] for match in matches} == {"article"}
    assert counts["article"] == 2


def test_vector_match_uses_cosine_threshold() -> None:
    from src.workers.submission_dedup import _pack_embedding

    matches, counts = submission_archive_processing._build_prior_item_matches(
        [
            {
                "id": "feedback-item",
                "article_id": None,
                "norm_title_hash": "feedback-hash",
                "embedding": _pack_embedding(np.asarray([3.0, 0.0])),
                "embedding_model": "BAAI/bge-large-zh",
            }
        ],
        [
            {
                "id": "prior-item",
                "article_id": None,
                "norm_title_hash": "prior-hash",
                "embedding": _pack_embedding(np.asarray([4.0, 0.0])),
                "embedding_model": "BAAI/bge-large-zh",
            }
        ],
        threshold=0.99,
    )

    assert matches[0]["match_method"] == "vector"
    assert matches[0]["similarity"] == pytest.approx(1.0)
    assert counts["vector"] == 1


def test_vector_match_includes_similarity_equal_to_threshold() -> None:
    from src.workers.submission_dedup import _pack_embedding

    matches, counts = submission_archive_processing._build_prior_item_matches(
        [
            {
                "id": "feedback-item",
                "article_id": None,
                "norm_title_hash": "feedback-hash",
                "embedding": _pack_embedding(np.asarray([1.0, 0.0])),
                "embedding_model": "BAAI/bge-large-zh",
            }
        ],
        [
            {
                "id": "prior-item",
                "article_id": None,
                "norm_title_hash": "prior-hash",
                "embedding": _pack_embedding(np.asarray([1.0, 0.0])),
                "embedding_model": "BAAI/bge-large-zh",
            }
        ],
        threshold=1.0,
    )

    assert matches[0]["match_method"] == "vector"
    assert matches[0]["similarity"] == 1.0
    assert counts["vector"] == 1


def test_prior_matching_refetches_article_id_after_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.fetch_count = 0
            self.persisted: list[dict[str, Any]] = []
            self.completed: list[str] = []
            self.inherit_calls: list[dict[str, Any]] = []

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            assert report_id == "report-1"
            self.fetch_count += 1
            return {
                "id": report_id,
                "report_type": "feedback",
                "report_date": date(2026, 9, 2),
                "compiled_date": date(2026, 9, 1),
                "items": [
                    {
                        "id": "feedback-item",
                        "article_id": (
                            None if self.fetch_count == 1 else "article-1"
                        ),
                    }
                ],
            }

        def fetch_item_match_inputs(
            self,
            item_ids: list[str],
        ) -> list[dict[str, Any]]:
            assert self.fetch_count == 2
            assert item_ids == ["feedback-item"]
            return [
                {
                    "id": "feedback-item",
                    "article_id": "article-1",
                    "norm_title_hash": "feedback-hash",
                    "embedding": None,
                    "embedding_model": None,
                }
            ]

        def fetch_prior_submission_candidates(self, **kwargs: Any) -> list[dict[str, Any]]:
            assert kwargs == {
                "compiled_date": date(2026, 9, 1),
                "lookback_days": 7,
            }
            return [
                {
                    "id": "prior-item",
                    "article_id": "article-1",
                    "norm_title_hash": "prior-hash",
                    "embedding": None,
                    "embedding_model": None,
                }
            ]

        def replace_item_duplicate_matches(self, **kwargs: Any) -> int:
            self.persisted = list(kwargs["matches"])
            return len(self.persisted)

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.inherit_calls.append(kwargs)
            return [{"id": "feedback-item"}]

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(
        submission_archive_processing,
        "get_adapter",
        lambda: adapter,
    )
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: 0,
    )

    result = submission_archive_processing.process_report_prior_matches(
        "report-1"
    )

    assert namespace.fetch_count == 2
    assert namespace.persisted[0]["match_method"] == "article"
    assert namespace.completed == ["report-1"]
    assert result["article"] == 1
    # 判定完立即对本期全部条目尝试从更早条目带回原文
    assert namespace.inherit_calls == [{"item_ids": ["feedback-item"]}]
    assert result["inherited_links"] == 1


def test_prior_match_recompute_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.rows: list[dict[str, Any]] = []
            self.completed: list[str] = []

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            return {
                "id": report_id,
                "report_type": "feedback",
                "report_date": date(2026, 9, 2),
                "compiled_date": date(2026, 9, 1),
                "items": [{"id": "feedback-item"}],
            }

        def fetch_item_match_inputs(self, _item_ids: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "id": "feedback-item",
                    "article_id": None,
                    "norm_title_hash": "same-hash",
                    "embedding": None,
                    "embedding_model": None,
                }
            ]

        def fetch_prior_submission_candidates(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "id": "prior-item",
                    "article_id": None,
                    "norm_title_hash": "same-hash",
                    "embedding": None,
                    "embedding_model": None,
                }
            ]

        def replace_item_duplicate_matches(self, **kwargs: Any) -> int:
            self.rows = [dict(match) for match in kwargs["matches"]]
            return len(self.rows)

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(submission_archive_processing, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: 0,
    )

    first = submission_archive_processing.process_report_prior_matches("report-1")
    first_rows = list(namespace.rows)
    second = submission_archive_processing.process_report_prior_matches("report-1")

    assert first == second
    assert namespace.rows == first_rows
    assert namespace.completed == ["report-1", "report-1"]


def test_non_feedback_report_skips_prior_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.completed: list[str] = []

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            return {"id": report_id, "report_type": "zongbao", "items": []}

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(submission_archive_processing, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: pytest.fail("non-feedback must not backfill here"),
    )

    result = submission_archive_processing.process_report_prior_matches(
        "report-1"
    )

    assert result["matches"] == 0
    assert namespace.completed == []


def test_prior_matching_marks_completed_when_candidates_are_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.fetch_count = 0
            self.completed: list[str] = []
            self.replaced = False

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            self.fetch_count += 1
            return {
                "id": report_id,
                "report_type": "feedback",
                "report_date": date(2026, 9, 2),
                "compiled_date": date(2026, 9, 1),
                "items": [{"id": "feedback-item"}],
            }

        def fetch_item_match_inputs(
            self,
            _item_ids: list[str],
        ) -> list[dict[str, Any]]:
            return []

        def fetch_prior_submission_candidates(
            self,
            **_kwargs: Any,
        ) -> list[dict[str, Any]]:
            return []

        def replace_item_duplicate_matches(self, **kwargs: Any) -> int:
            assert kwargs["matches"] == []
            self.replaced = True
            return 0

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(submission_archive_processing, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: 0,
    )

    result = submission_archive_processing.process_report_prior_matches(
        "report-1"
    )

    assert result["candidates"] == 0
    assert namespace.replaced is True
    assert namespace.completed == ["report-1"]


def test_prior_matching_marks_completed_when_processing_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.completed: list[str] = []
            self.report = {
                "id": "report-1",
                "report_type": "feedback",
                "compiled_date": date(2026, 9, 1),
                "prior_match_completed_at": None,
                "items": [],
            }

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            assert report_id == "report-1"
            return self.report

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)
            self.report["prior_match_completed_at"] = "completed"

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(submission_archive_processing, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: (_ for _ in ()).throw(RuntimeError("embedding failed")),
    )

    with pytest.raises(RuntimeError, match="embedding failed"):
        submission_archive_processing.process_report_prior_matches("report-1")

    assert namespace.completed == ["report-1"]
    assert namespace.report["prior_match_completed_at"] == "completed"


def test_recompute_single_and_all_reports_use_completion_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Namespace:
        def __init__(self) -> None:
            self.completed: list[str] = []

        def fetch_report(self, report_id: str) -> dict[str, Any]:
            return {
                "id": report_id,
                "report_type": "feedback",
                "report_date": date(2026, 9, 2),
                "compiled_date": date(2026, 9, 1),
                "items": [],
            }

        def fetch_report_ids_by_type(self, report_type: str) -> list[str]:
            assert report_type == "feedback"
            return ["report-all"]

        def fetch_item_match_inputs(
            self,
            _item_ids: list[str],
        ) -> list[dict[str, Any]]:
            return []

        def fetch_prior_submission_candidates(
            self,
            **_kwargs: Any,
        ) -> list[dict[str, Any]]:
            return []

        def replace_item_duplicate_matches(self, **_kwargs: Any) -> int:
            return 0

        def inherit_prior_item_links(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def mark_prior_match_completed(self, report_id: str) -> None:
            self.completed.append(report_id)

    namespace = Namespace()
    adapter = type("Adapter", (), {"submission_archive": namespace})()
    monkeypatch.setattr(submission_archive_processing, "get_adapter", lambda: adapter)
    monkeypatch.setattr(
        submission_archive_processing,
        "backfill_archive_embeddings",
        lambda: 0,
    )

    single = submission_archive_processing.recompute_feedback_prior_matches(
        "report-single"
    )
    all_reports = (
        submission_archive_processing.recompute_feedback_prior_matches()
    )

    assert single["reports"] == 1
    assert all_reports["reports"] == 1
    assert namespace.completed == ["report-single", "report-all"]
