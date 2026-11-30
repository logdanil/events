"""Отправка событий в дашборд: состав данных, сбои, вызов после проверок."""
from __future__ import annotations

import dataclasses
import json
from datetime import date, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app import dashboard, db, health, main

URL = "https://dashboard.test/api/corp-events/push"
TOKEN = "dashboard-test-token"
_AsyncClient = httpx.AsyncClient


def _event(fingerprint: str, **extra) -> dict:
    return {"fingerprint": fingerprint, "asset_code": "SPYF", "event_type": "dividend",
            "title": "Дивиденд", "summary_ru": "Суть", "source_url": "https://example.com/a",
            "confidence": 0.9, "severity": "MEDIUM", "status": "confirmed",
            "key_parameters_json": json.dumps([{"label": "Размер", "value": "1.9"}]), **extra}


@pytest.fixture
def push_env(seeded_db, monkeypatch):
    """Дашборд-заглушка: собирает запросы, отвечает кодами из responses."""
    monkeypatch.setattr(dashboard, "settings", dataclasses.replace(
        seeded_db, dashboard_push_url=URL, dashboard_push_token=TOKEN))
    monkeypatch.setattr("app.retry.asyncio.sleep", AsyncMock())
    health.pending_alerts.clear()
    requests, responses = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        code = responses.pop(0) if responses else 200
        headers = {"location": "https://elsewhere.test/"} if code == 307 else {}
        return httpx.Response(code, json={"stored": 1, "unmapped": []}, headers=headers)

    monkeypatch.setattr(dashboard.httpx, "AsyncClient",
                        lambda **kw: _AsyncClient(transport=httpx.MockTransport(handler), **kw))
    yield requests, responses
    health.pending_alerts.clear()


@pytest.mark.asyncio
async def test_disabled_without_settings(seeded_db, monkeypatch):
    monkeypatch.setattr(dashboard, "settings", dataclasses.replace(
        seeded_db, dashboard_push_url="", dashboard_push_token=""))
    monkeypatch.setattr(dashboard, "build_snapshot", lambda: pytest.fail("снимок не нужен"))
    assert await dashboard.push() is False


@pytest.mark.asyncio
async def test_push_sends_whole_list_without_service_data(push_env):
    requests, _ = push_env
    db.add_subscriber(987654321)
    db.save_event(_event("a", effective_date="2030-01-02", recommended_action="внутреннее"))
    db.save_event(_event("test", is_test=1, title="Тестовое"))
    assert await dashboard.push() is True
    assert str(requests[0].url) == URL
    assert requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    raw = requests[0].content.decode()
    event, = json.loads(raw)["events"]
    assert event["asset_code"] == "SPYF" and event["type_label"] == "Дивиденд"
    assert event["effective_date"] == "2030-01-02" and event["detected_at"]
    assert event["key_parameters"] == [{"label": "Размер", "value": "1.9"}]
    assert "987654321" not in raw and "recommended_action" not in raw and "raw_json" not in raw


@pytest.mark.asyncio
async def test_deleted_event_leaves_next_snapshot(push_env):
    requests, _ = push_env
    row_id = db.save_event(_event("a"))
    await dashboard.push()
    db.delete_event(row_id)
    await dashboard.push()
    assert [len(json.loads(r.content)["events"]) for r in requests] == [1, 0]


def test_export_keeps_recent_and_upcoming(seeded_db):
    for name in ("old", "future", "recent"):
        db.save_event(_event(name, effective_date=str(date.today() + timedelta(days=30))
                             if name == "future" else None))
    with db.connect() as conn:
        conn.execute("UPDATE events SET detected_at='2020-01-01 00:00:00' WHERE fingerprint IN ('old','future')")
    assert {e["fingerprint"] for e in db.events_for_export(365, 100)} == {"future", "recent"}
    assert len(db.events_for_export(365, 1)) == 1


@pytest.mark.asyncio
async def test_temporary_error_is_retried(push_env):
    requests, responses = push_env
    responses += [502, 200]
    assert await dashboard.push() is True
    assert len(requests) == 2
    assert not health.pending_alerts


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 307])
async def test_rejection_is_reported_once_and_not_retried(push_env, code):
    requests, responses = push_env
    responses += [code]
    assert await dashboard.push() is False
    assert len(requests) == 1, "ни повтора, ни перехода по перенаправлению"
    assert f"HTTP {code}" in health.pending_alerts[0]["message"]
    assert TOKEN not in json.dumps(health.pending_alerts, ensure_ascii=False)


@pytest.mark.asyncio
async def test_broken_snapshot_does_not_raise(push_env, monkeypatch):
    requests, _ = push_env

    def broken():
        raise RuntimeError("база недоступна")
    monkeypatch.setattr(dashboard, "build_snapshot", broken)
    assert await dashboard.push() is False
    assert not requests


@pytest.mark.asyncio
async def test_scheduled_scan_pushes_after_telegram(seeded_db, monkeypatch):
    calls = []

    def step(name, result=None):
        async def run(*args, **kwargs):
            calls.append(name)
            return result
        return run
    monkeypatch.setattr(main.monitor, "scan_all", step("scan", []))
    monkeypatch.setattr(main, "send_events", step("telegram"))
    monkeypatch.setattr(main.dashboard, "push", step("dashboard"))
    monkeypatch.setattr(main, "notify_health", step("health"))
    monkeypatch.setattr("app.bot.scan_report_recipients", lambda has_events: [])
    await main.scheduled_scan(AsyncMock())
    assert calls == ["scan", "telegram", "dashboard", "health"]
