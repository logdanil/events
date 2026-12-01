"""Мониторинг кредитного риска: фильтр, правила приёма, повторы, уведомления и сводка."""
from __future__ import annotations

from urllib.parse import unquote_plus

import pytest

from app import assets_sync, credit, db, emailer, formatters, llm, matcher
from app.llm import LLMProvider, LLMUsage
from app.monitor import Monitor, ScanStats


@pytest.mark.parametrize("title", [
    "Fitch Downgrades Flowers Foods to 'BB'; Outlook Negative",
    "Moody’s Ratings assigns first-time A2 ratings to Hon Hai; outlook stable",
    "NVIDIA Corp. 'AA' Ratings Placed On CreditWatch Negative On Rising M&G Risk",
    "Company files for Chapter 11 protection",
    "Company misses coupon payment on 2029 notes",
    "Company announces debt restructuring with bondholders",
    "Auditor raises going concern doubt",
    "Компания объявила дефолт по облигациям",
])
def test_credit_publications_pass_keyword_filter(title):
    assert matcher.has_corporate_keywords({"title": title, "text": ""})


@pytest.mark.parametrize("title", [
    "Analyst upgrade sends Tesla shares higher",
    "Tesla downgraded by Morgan Stanley on valuation",
    "Trump administration announces tariffs",
])
def test_stock_recommendations_are_not_credit_keywords(title):
    assert not matcher.has_corporate_keywords({"title": title, "text": ""})


def test_new_types_are_in_classifier_prompt():
    for t in credit.NEW_CREDIT_TYPES:
        assert t in llm.EVENT_TYPES
        assert t in llm.PROMPT_HEADER
    assert '"rating_agency"' in llm.PROMPT_HEADER


def test_news_query_adds_credit_terms_for_issuers_only():
    share = {"code": "INTC", "name": "Акции Intel Corporation (INTC)", "instrument_type": "SHARE",
             "underlying_ticker": "INTC", "aliases": []}
    etf = {"code": "SPYF", "name": "SPDR S&P 500 ETF Trust", "instrument_type": "ETF",
           "underlying_ticker": "SPY", "aliases": []}
    assert "Moody's" in unquote_plus(assets_sync._news_query(share))
    assert '"Chapter 11"' in unquote_plus(assets_sync._news_query(share))
    assert "Moody's" not in unquote_plus(assets_sync._news_query(etf))


def test_agency_feeds_are_seeded(tmp_db):
    urls = {s["url"] for s in db.list_source_defs()}
    for site in ("fitchratings.com", "spglobal.com/ratings", "ratings.moodys.com"):
        assert any(f"site:{site}" in u for u in urls)


@pytest.mark.parametrize("raw, expected", [
    ("S&P Global Ratings", "S&P"), ("Standard & Poor's", "S&P"),
    ("Moody's Investors Service", "Moody's"), ("Moody’s Ratings", "Moody's"),
    ("Fitch Ratings", "Fitch"), ("АКРА", None), (None, None), ("", None),
])
def test_normalize_agency(raw, expected):
    assert credit.normalize_agency(raw) == expected


def test_rejection_reason():
    assert credit.rejection_reason("credit_rating_downgrade", "SHARE", "Fitch") == ""
    assert credit.rejection_reason("payment_default", "ADR", None) == ""
    assert "агентств" not in credit.rejection_reason("payment_default", "ADR", None)
    assert credit.rejection_reason("credit_rating_downgrade", "SHARE", None)
    assert credit.rejection_reason("credit_rating_downgrade", "ETF", "Fitch")
    assert credit.rejection_reason("payment_default", "CRYPTO", None)
    # Банкротство остаётся общим типом для всех инструментов, как до кредитного мониторинга.
    assert credit.rejection_reason("bankruptcy", "ETF", None) == ""
    assert credit.rejection_reason("stock_split", "ETF", None) == ""


def test_credit_severity_defaults():
    assert formatters.classify_severity("payment_default") == "CRITICAL"
    assert formatters.classify_severity("credit_rating_downgrade") == "HIGH"
    # Не «высокая» из-за слова upgrade в правилах для обновления сети.
    assert formatters.classify_severity("credit_rating_upgrade") == "MEDIUM"
    assert formatters.classify_severity("credit_rating_upgrade", "low") == "LOW"


class CreditProvider(LLMProvider):
    """Классифицирует публикацию по заданному в тексте агентству и типу."""
    name, model = "fake", "fake"

    async def classify_batch(self, items):
        results = []
        for it in items:
            agency, event_type = it["text"].split("|")
            results.append({"index": it["index"], "asset_code": it["asset"].split(" — ")[0],
                            "about_asset": True, "is_event": True, "event_type": event_type,
                            "severity": "high", "confidence": 0.9, "status": "confirmed",
                            "summary": f"{agency}: {event_type}", "rating_agency": agency or None,
                            "key_parameters": [{"label": "Рейтинг: стало", "value": "BB"}]})
        return results, LLMUsage(calls=1)


def _pub(n: int, code: str, agency: str, event_type: str) -> dict:
    url = f"https://news.example.com/{n}"
    title = f"Rating news {n}"
    return {"url": url, "title": title, "text": f"{agency}|{event_type}", "published_at": None,
            "source": "Test", "url_hash": matcher.url_hash(url), "title_hash": matcher.title_hash(title),
            "asset_codes": [code]}


async def _run(monitor: Monitor, pubs: list[dict]) -> list[dict]:
    stats = ScanStats()
    return monitor.save_events(await monitor.classify(pubs, stats), stats)


@pytest.mark.asyncio
async def test_credit_events_accept_dedup_and_reject(tmp_db):
    db.upsert_asset("INTC", "Акции Intel Corporation (INTC)", "SHARE", aliases=["Intel"])
    db.upsert_asset("SPYF", "SPDR S&P 500 ETF Trust", "ETF", aliases=["SPY"])
    monitor = Monitor.__new__(Monitor)
    monitor.llm = CreditProvider()

    saved = await _run(monitor, [_pub(1, "INTC", "Fitch Ratings", "credit_rating_downgrade")])
    assert len(saved) == 1 and saved[0]["rating_agency"] == "Fitch"
    # Другое агентство с тем же действием — отдельное событие; то же агентство — повтор.
    assert len(await _run(monitor, [_pub(2, "INTC", "Moody's", "credit_rating_downgrade")])) == 1
    assert await _run(monitor, [_pub(3, "INTC", "Fitch", "credit_rating_downgrade")]) == []
    # Рейтинг без одного из трёх агентств, кредитное событие фонда — не принимаются.
    assert await _run(monitor, [_pub(4, "INTC", "", "credit_rating_downgrade")]) == []
    assert await _run(monitor, [_pub(5, "SPYF", "", "payment_default")]) == []
    assert len(await _run(monitor, [_pub(6, "INTC", "", "payment_default")])) == 1

    stored = db.credit_events_since(24, credit.CREDIT_TYPES)
    assert sorted((e["event_type"], e["rating_agency"] or "") for e in stored) == [
        ("credit_rating_downgrade", "Fitch"), ("credit_rating_downgrade", "Moody's"),
        ("payment_default", "")]


def test_credit_event_messages_are_marked():
    event = {"id": 7, "asset_code": "INTC", "event_type": "credit_rating_downgrade",
             "rating_agency": "S&P", "summary_ru": "S&P понизило рейтинг Intel до BBB-.",
             "source_url": "https://www.spglobal.com/ratings/x", "confidence": 0.9}
    short = formatters.format_event_short(event)
    assert "🚨 <b>Понижение кредитного рейтинга</b>" in short
    assert f"{formatters.CREDIT_MARK} · S&amp;P" in short
    full = formatters.format_event_full(event)
    assert "<b>Рейтинговое агентство:</b> S&amp;P" in full
    assert emailer.event_subject(event).endswith("[Кредитный риск] INTC — Понижение кредитного рейтинга · S&P")
    corporate = {"asset_code": "SPYF", "event_type": "stock_split"}
    assert formatters.CREDIT_MARK not in formatters.format_event_short(corporate)
    assert "[Кредитный риск]" not in emailer.event_subject(corporate)


def test_credit_digest_sections():
    day = [
        {"id": 1, "asset_code": "INTC", "event_type": "credit_rating_downgrade", "rating_agency": "Fitch",
         "summary_ru": "Fitch понизило рейтинг.", "detected_at": "2026-12-01 10:00:00"},
        {"id": 2, "asset_code": "CRWV", "event_type": "payment_default",
         "summary_ru": "Пропущен купон.", "detected_at": "2026-12-01 11:00:00"},
    ]
    month = day + [{"id": 3, "asset_code": "INTC", "event_type": "credit_watch", "rating_agency": "S&P",
                    "detected_at": "2026-11-20 09:00:00"}]
    text = formatters.format_credit_digest(day, month, issuers=95, narrative="Негативные сигналы у двух эмитентов.")
    assert "Рейтинговые действия S&amp;P, Moody's, Fitch</b> — 1" in text
    assert "Кредитные события</b> — 1" in text
    assert "Негативные сигналы у двух эмитентов." in text
    # Дефолт (критический) — первым в списке эмитентов за 30 дней.
    month_block = text.split("за 30 дней")[1]
    assert month_block.index("CRWV") < month_block.index("INTC")
    assert "пересмотр кредитного рейтинга (S&amp;P)" in month_block
    assert "95 эмитентов" in text and "/event 1" in text

    empty = formatters.format_credit_digest([], [], issuers=95)
    assert "не обнаружено" in empty and "30 дней" not in empty


class NarrativeLLM(LLMProvider):
    name, model = "fake", "fake"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.prompts: list[str] = []

    async def classify_batch(self, items):
        return [], LLMUsage()

    async def generate(self, prompt, max_output_tokens=1024):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("Gemini down")
        return "Негативный сигнал у Intel.", LLMUsage(calls=1)


def _credit_event(**overrides) -> dict:
    from app.monitor import _normalize_event
    raw = {"event_type": "credit_rating_downgrade", "severity": "high", "confidence": 0.9,
           "summary": "Fitch понизило рейтинг Intel до BBB.", "rating_agency": "Fitch",
           "title": "Fitch Downgrades Intel", "sources": [{"name": "Fitch", "url": "https://fitch.example/1"}]}
    return _normalize_event("INTC", {**raw, **overrides})


@pytest.mark.asyncio
async def test_credit_digest_goes_to_all_channels(tmp_db, monkeypatch):
    """Сводка кредитного риска: Telegram администратору и подписчикам, письмо всем адресам."""
    import dataclasses
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app import main as app_main
    from app.config import settings

    db.upsert_asset("INTC", "Акции Intel Corporation (INTC)", "SHARE", aliases=["Intel"])
    db.save_event(_credit_event())
    db.save_event({**_credit_event(event_type="stock_split", rating_agency=None), "fingerprint": "split"})
    db.add_subscriber(222)
    db.add_email_recipient("dest@example.com")
    monkeypatch.setattr(app_main.emailer, "settings", dataclasses.replace(
        settings, smtp_host="smtp.test", smtp_user="u@test", smtp_password="secret"))
    fake_llm = NarrativeLLM()
    monkeypatch.setattr(app_main.monitor, "llm", fake_llm)
    sent_mail = AsyncMock(return_value=True)
    monkeypatch.setattr(app_main.emailer, "send_email", sent_mail)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    await app_main.send_credit_digest(SimpleNamespace(application=SimpleNamespace(bot=bot)))

    chats = [c.kwargs["chat_id"] for c in bot.send_message.await_args_list]
    assert chats == [111, 222]
    text = bot.send_message.await_args.kwargs["text"]
    assert "Кредитный риск: сводка дня" in text and "Негативный сигнал у Intel." in text
    assert "Понижение кредитного рейтинга · Fitch" in text
    assert "Дробление" not in text, "корпоративные события в кредитную сводку не попадают"
    assert bot.send_message.await_args.kwargs["disable_notification"] is False
    assert "Понижение кредитного рейтинга" in fake_llm.prompts[0]
    subject = sent_mail.await_args.args[0]
    assert subject.startswith("💳 Кредитный риск: сводка дня")


@pytest.mark.asyncio
async def test_credit_digest_without_events_and_switch(tmp_db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app import main as app_main

    fake_llm = NarrativeLLM(fail=True)
    monkeypatch.setattr(app_main.monitor, "llm", fake_llm)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    context = SimpleNamespace(application=SimpleNamespace(bot=bot))
    await app_main.send_credit_digest(context)
    kwargs = bot.send_message.await_args.kwargs
    assert "не обнаружено" in kwargs["text"] and kwargs["disable_notification"] is True
    assert fake_llm.prompts == [], "без событий модель не вызывается"

    db.set_setting(app_main.CREDIT_DIGEST_KEY, "0")
    bot.send_message.reset_mock()
    await app_main.send_credit_digest(context)
    bot.send_message.assert_not_awaited()


def test_agency_feed_brand_is_enough_for_issuers(tmp_db):
    db.upsert_asset("INTC", "Акции Intel Corporation (INTC)", "SHARE", aliases=["Intel"])
    db.upsert_asset("SPYF", "SPDR S&P 500 ETF Trust", "ETF", aliases=["SPY"])
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    pub = {"title": "Fitch Downgrades Intel Corp. to 'BBB'; Outlook Negative - Fitch Ratings",
           "text": "", "source_type": "NEWS", "subscribers": []}
    agency = matcher.match_publication({**pub, "source": "Fitch Ratings — " + credit.AGENCY_FEED_MARK}, profiles)
    other = matcher.match_publication({**pub, "source": "Bing News"}, profiles)
    assert [(r.asset_code, r.confidence) for r in agency] == [("INTC", "medium")]
    assert [(r.asset_code, r.confidence) for r in other] == [("INTC", "low")]
