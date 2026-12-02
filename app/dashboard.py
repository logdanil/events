"""Отправка событий в дашборд MOEX FORTS.

После каждой проверки уходит весь актуальный список: дашборд заменяет им прежний.
Поэтому пропущенная отправка восстанавливается следующей, а удалённое здесь
событие исчезает и там. Передаются только поля из event_payload(): подписчиков,
настроек и служебных данных в запросе нет. Сбой отправки не мешает уведомлениям.
Без DASHBOARD_PUSH_URL и DASHBOARD_PUSH_TOKEN отправка выключена.
"""
from __future__ import annotations

import asyncio
import json
import logging

import httpx

from app import db, formatters, health, ru_issuers
from app.config import settings
from app.retry import with_retries

log = logging.getLogger(__name__)

EXPORT_DAYS = 365
EXPORT_LIMIT = 1000     # дашборд принимает не больше 2000
TIMEOUT = 20
# Отправки идут по очереди: более старый список не должен перезаписать новый.
_lock = asyncio.Lock()


def enabled() -> bool:
    return bool(settings.dashboard_push_url and settings.dashboard_push_token)


def _key_parameters(raw) -> list[dict]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return []
    return [p for p in value if isinstance(p, dict)] if isinstance(value, list) else []


def event_payload(e: dict, names: dict[str, str]) -> dict:
    return {
        "id": e["id"], "asset_code": e["asset_code"], "asset_name": names.get(e["asset_code"]),
        "event_type": e["event_type"], "type_label": formatters.event_type_ru(e["event_type"]),
        "title": e["title"], "summary": e["summary_ru"], "impact": e["impact_ru"],
        "severity": formatters.classify_severity(e["event_type"], e["severity"]),
        "status": e["status"],
        "event_date": e["event_date"], "effective_date": e["effective_date"],
        "detected_at": e["detected_at"],
        "source_url": e["source_url"], "source_name": e["source_name"],
        "key_parameters": _key_parameters(e["key_parameters_json"]),
        **_market(e["asset_code"]),
    }


def _market(asset_code: str) -> dict:
    """Российский эмитент: дашборд находит фьючерсы по тикерам его акций."""
    if not asset_code.startswith(db.CALENDAR_ONLY_PREFIX):
        return {}
    return {"market": "RU", "tickers": ru_issuers.tickers_for(asset_code)}


def build_snapshot() -> dict:
    names = {a["code"]: a["name"] for a in db.list_assets()} | ru_issuers.NAMES
    run = db.last_ok_run()
    return {
        "last_scan": (run["finished_at"] or run["started_at"]) if run else None,
        "events": [event_payload(e, names) for e in db.events_for_export(EXPORT_DAYS, EXPORT_LIMIT)],
    }


async def push() -> bool:
    """Отправляет список событий. Исключений не бросает: сбой — в лог и /health."""
    if not enabled():
        return False
    async with _lock:
        try:
            snapshot = await asyncio.to_thread(build_snapshot)

            async def call() -> dict:
                # Перенаправления не выполняются: ключ уходит только на заданный адрес.
                async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
                    response = await client.post(
                        settings.dashboard_push_url, json=snapshot,
                        headers={"Authorization": f"Bearer {settings.dashboard_push_token}"})
                if not response.is_success:
                    raise httpx.HTTPStatusError(f"HTTP {response.status_code}",
                                                request=response.request, response=response)
                return response.json()

            result = await with_retries(call, what="Отправка в дашборд", attempts=3)
            log.info("Дашборд: отправлено %d событий, принято %s, без контрактов: %s",
                     len(snapshot["events"]), result.get("stored"),
                     ", ".join(result.get("unmapped") or []) or "нет")
            error: Exception | None = None
        except Exception as exc:
            log.warning("Дашборд: отправка не удалась: %s: %s", type(exc).__name__, exc)
            error = exc
        try:
            alert = health.check_delivery("dashboard", "events", error)
            if alert:
                health.pending_alerts.append(alert)
        except Exception:
            log.exception("Дашборд: не удалось записать состояние отправки")
        return error is None
