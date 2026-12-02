"""Российские эмитенты: фильтры, сохранение без рассылки, выдача только в дашборд."""
from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app import dashboard, db, ru_issuers
from app.llm import LLMUsage

TODAY = date.today().isoformat()


def _pub(title: str, text: str = "", url: str = "https://www.finam.ru/publications/item/a-1/?utm_source=rss") -> dict:
    return {"url": url, "title": title, "text": text, "published_at": TODAY,
            "published_dt": datetime.now(timezone.utc), "source": "Финам: новости компаний"}


@pytest.mark.parametrize("text, codes", [
    ("Акционеры «Газпром нефти» утвердили дивиденды", ["RU:SIBN"]),
    ("Совет директоров «Газпрома» рекомендовал дивиденды", ["RU:GAZP"]),
    ("Газпромбанк разместил облигации", []),
    ("«Лента» проведет допэмиссию", ["RU:LENT"]),
    ("Лента новостей: дивиденды", []),
    ("Акционеры «ИКС 5» утвердили дивиденды", ["RU:X5"]),
    ("МТС Банк выплатит дивиденды", []),
    ("МТС выплатит дивиденды", ["RU:MTSS"]),
    ("«Россети Ленэнерго» выплатят дивиденды", []),
    ("Акционеры «Самолёта» решили не выплачивать дивиденды", ["RU:SMLT"]),
])
def test_match_issuers(text, codes):
    assert ru_issuers.match_issuers(text) == codes


def test_keywords():
    assert ru_issuers.has_keywords("Совет директоров рекомендовал дивиденды")
    assert ru_issuers.has_keywords("Акционеры одобрили консолидацию акций")
    assert not ru_issuers.has_keywords("Акции «Газпрома» опустились ниже 100 рублей")


def test_select_filters_and_dedups(seeded_db):
    stats = ru_issuers.RuStats()
    pubs = [
        _pub("Совет директоров «ФосАгро» рекомендовал дивиденды", url="https://f/x?utm=1"),
        _pub("Совет директоров «ФосАгро» рекомендовал дивиденды", url="https://f/x?utm=2"),
        _pub("Акции «Газпрома» опустились ниже 100 рублей", url="https://f/y"),
    ]
    candidates, dropped = ru_issuers.select(pubs, stats)
    assert [c["asset_codes"] for c in candidates] == [["RU:PHOR"]]
    assert candidates[0]["url"] == "https://f/x"
    assert len(dropped) == 1 and stats.new == 2
    ru_issuers.remember(dropped + [candidates[0]["url_hash"]])
    assert ru_issuers.select(pubs, ru_issuers.RuStats()) == ([], [])


class _Provider:
    name, model = "gemini", "gemini-test"

    def __init__(self, results):
        self.results = results
        self.calls = 0

    async def classify_batch(self, items):
        self.calls += 1
        return self.results, LLMUsage(calls=1, input_tokens=100, output_tokens=50, cost_usd=0.0001)


def _classification(**extra) -> dict:
    return {"index": 0, "asset_code": "RU:PHOR", "about_asset": True, "is_event": True,
            "event_type": "dividend", "severity": "high", "confidence": 0.95,
            "summary": "СД рекомендовал дивиденды 300 ₽", "publication_date": TODAY,
            "effective_date": "2026-12-20", "status": "preliminary", **extra}


@pytest.mark.asyncio
async def test_scan_saves_without_broadcast(seeded_db, monkeypatch):
    content = (
        "<rss><channel><item><title>Совет директоров «ФосАгро» рекомендовал дивиденды</title>"
        "<link>https://www.finam.ru/publications/item/phor-1/?utm_source=rss</link>"
        f"<pubDate>{datetime.now(timezone.utc):%a, %d %b %Y %H:%M:%S +0000}</pubDate></item></channel></rss>"
    ).encode()
    monkeypatch.setattr(ru_issuers.fetcher, "fetch", AsyncMock(return_value=content))
    provider = _Provider([_classification()])

    stats = await ru_issuers.scan(None, provider)
    assert stats.saved == 1 and stats.llm_calls == 1

    exported = db.events_for_export(365, 100)
    assert [e["asset_code"] for e in exported] == ["RU:PHOR"]
    assert exported[0]["sent_at"]                       # помечено доставленным сразу
    assert db.unsent_events() == []
    assert db.recent_events() == []
    assert db.events_since_hours(24) == []

    # Повторная проверка: ссылка уже просмотрена — модель не вызывается.
    stats = await ru_issuers.scan(None, provider)
    assert provider.calls == 1 and stats.saved == 0


@pytest.mark.asyncio
async def test_scan_rejects_and_failed_batch_retries(seeded_db, monkeypatch):
    content = (
        "<rss><channel><item><title>«ФосАгро» может выплатить дивиденды, считают аналитики</title>"
        "<link>https://www.finam.ru/publications/item/phor-2/</link></item></channel></rss>").encode()
    monkeypatch.setattr(ru_issuers.fetcher, "fetch", AsyncMock(return_value=content))

    class Failing(_Provider):
        async def classify_batch(self, items):
            raise RuntimeError("LLM down")

    stats = await ru_issuers.scan(None, Failing([]))
    assert stats.saved == 0 and stats.errors == 0
    # Сбойный батч не запоминается — публикация вернётся в следующую проверку.
    provider = _Provider([_classification(is_event=False)])
    stats = await ru_issuers.scan(None, provider)
    assert provider.calls == 1 and stats.saved == 0
    assert db.events_for_export(365, 100) == []


@pytest.mark.asyncio
async def test_feed_failure_is_quiet(seeded_db, monkeypatch):
    monkeypatch.setattr(ru_issuers.fetcher, "fetch", AsyncMock(side_effect=RuntimeError("403")))
    stats = await ru_issuers.scan(None, _Provider([]))
    assert stats.errors == 1 and stats.saved == 0


def test_dashboard_payload_has_market_and_tickers(seeded_db):
    event = {"fingerprint": "ru-1", "asset_code": "RU:SBER", "event_type": "dividend",
             "title": "Дивиденды Сбербанка", "summary_ru": "Суть", "source_url": "https://f/z",
             "confidence": 0.9, "severity": "HIGH", "status": "confirmed"}
    db.save_event(event)
    snapshot = dashboard.build_snapshot()
    item = next(e for e in snapshot["events"] if e["asset_code"] == "RU:SBER")
    assert item["market"] == "RU" and item["tickers"] == ["SBER", "SBERP"]
    assert item["asset_name"] == "Сбербанк"
    other = [e for e in snapshot["events"] if not e["asset_code"].startswith("RU:")]
    assert all("market" not in e for e in other)


@pytest.mark.parametrize("text, codes", [
    ("Акционеры Магнита утвердили дивиденды", ["RU:MGNT"]),
    ("Магнит притягивает инвесторов: дивиденды", []),
    ("Совет директоров Полюса рекомендовал сплит", ["RU:PLZL"]),
])
def test_common_word_names(text, codes):
    assert ru_issuers.match_issuers(text) == codes
