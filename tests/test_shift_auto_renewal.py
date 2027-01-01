from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from src.console import shift_auto_renewal
from src.console.app import create_app


def test_console_renews_shifts_on_startup_without_any_page_visit(monkeypatch) -> None:
    called = threading.Event()

    def fake_ensure() -> dict[str, object]:
        called.set()
        return {"inserted": 0, "unassigned_weekdays": []}

    monkeypatch.setattr(shift_auto_renewal, "ensure_upcoming_shifts", fake_ensure)

    with TestClient(create_app()):
        assert called.wait(timeout=5)


def test_console_keeps_renewing_after_a_failure(monkeypatch) -> None:
    attempts: list[int] = []
    renewed_twice = threading.Event()

    def flaky_ensure() -> dict[str, object]:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("database not ready")
        if len(attempts) == 3:
            renewed_twice.set()
        return {"inserted": 1, "unassigned_weekdays": []}

    monkeypatch.setattr(shift_auto_renewal, "ensure_upcoming_shifts", flaky_ensure)
    monkeypatch.setattr(shift_auto_renewal, "RETRY_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(shift_auto_renewal, "RENEWAL_INTERVAL_SECONDS", 0.01)

    with TestClient(create_app()):
        assert renewed_twice.wait(timeout=5)
