from __future__ import annotations

from pathlib import Path

from app import assets_sync, db

ROOT = Path(__file__).resolve().parent.parent
MD = ROOT / "underlyings_sources.md"


def test_parse_real_file():
    assets = assets_sync.parse_underlyings_md(MD)
    codes = [a["code"] for a in assets]
    assert len(assets) == 107  # 50 + 2 зерновых (SOYBEAN, CORN) + 6 криптоиндексов + 21 акция США + 27 акций США (фьючерсы с 10–17.11.2026) + Anthropic
    assert "SPYF" in codes and "IBIT" in codes and "TSM" in codes and "BR, BRM" in codes
    spyf = next(a for a in assets if a["code"] == "SPYF")
    assert spyf["isin"] == "US78462F1030"
    assert spyf["exchange"] == "NYSE"
    assert spyf["sources"] == ["https://www.ssga.com/us/en/intermediary/etfs/spdr-sp-500-etf-trust-spy"]
    # Дубликаты URL внутри секции схлопываются (NASD в файле дважды).
    nasd = next(a for a in assets if a["code"] == "NASD")
    assert len(nasd["sources"]) == 1
    # Товарные активы без ISIN.
    wti = next(a for a in assets if a["code"] == "WTI")
    assert wti["isin"] is None and wti["sources"]


def test_infer_instrument_type_and_english_alias():
    assert assets_sync.infer_instrument_type(
        "Американские депозитарные расписки на акции SAP SE") == "ADR"
    assert assets_sync.infer_instrument_type("Акции Samsung Electronics") == "SHARE"
    assert assets_sync.infer_instrument_type("iShares Bitcoin Trust ETF") == "ETF"
    assert assets_sync.infer_instrument_type("CME Crude Oil futures") == "ASSET"
    assert assets_sync.english_alias(
        "Американские депозитарные расписки на акции Alibaba Group Holding Limited"
    ) == "Alibaba Group Holding Limited"
    assert assets_sync.english_alias("Акции Samsung Electronics") == "Samsung Electronics"
    assert assets_sync.english_alias("iShares Bitcoin Trust ETF") is None


def test_sync_adds_missing_and_is_idempotent(tmp_db):
    # База знает только SPYF без ISIN и без источников.
    db.upsert_asset("SPYF", "SPDR S&P 500 ETF Trust (SPY)", "ETF", aliases=["SPY"])
    report = assets_sync.sync_from_md(MD)
    assert "TSM" in report["assets_added"] and "IBIT" in report["assets_added"]
    assert "SPYF" not in report["assets_added"]
    assert "SPYF" in report["isin_filled"]
    assert report["sources_added"] > 40

    tsm = db.get_asset("TSM")
    assert tsm["instrument_type"] == "ADR"
    assert tsm["isin"] == "US8740391003"
    assert len(tsm["sources"]) == 2, "страница nasdaq.com без пресс-релизов больше не подключается"
    assert tsm["underlying_ticker"] == "TSM", "тикер — из поля «Тикер» методологии"
    # Английский алиас достался matcher'у.
    assert any("Taiwan Semiconductor" in a for a in tsm["aliases"])
    resolved, _ = db.resolve_asset("Taiwan Semiconductor Manufacturing Company, Limited")
    assert resolved and resolved["code"] == "TSM"

    # KOREA: тикер EWY выведен из nasdaq-URL.
    korea = db.get_asset("KOREA")
    assert any(a == "EWY" for a in korea["aliases"])

    # Повторный запуск ничего не дублирует.
    report2 = assets_sync.sync_from_md(MD)
    assert report2["assets_added"] == [] and report2["sources_added"] == 0
    assert len(db.get_asset("TSM")["sources"]) == 2

def test_backup_sources_for_every_asset(tmp_db):
    db.upsert_asset("TSM", "Американские депозитарные расписки на акции Taiwan Semiconductor", "ADR")
    db.set_asset_field("TSM", "cik", "1046179")
    db.set_asset_field("TSM", "underlying_ticker", "TSM")
    db.upsert_asset("ALUM", "LME Aluminium", "ASSET")
    report = assets_sync.ensure_backup_sources()
    assert report["sec_added"] == 1 and report["news_added"] == 2
    tsm_urls = [s["url"] for s in db.get_asset("TSM")["sources"]]
    assert any("sec.gov" in u and "CIK=0001046179" in u for u in tsm_urls)
    assert any("news.google.com/rss/search" in u and "Taiwan+Semiconductor" in u for u in tsm_urls)
    alum_urls = [s["url"] for s in db.get_asset("ALUM")["sources"]]
    assert not any("sec.gov" in u for u in alum_urls), "без CIK SEC-лента не добавляется"
    assert any("news.google.com" in u and "margin" in u for u in alum_urls), \
        "запрос по товарному активу включает термины ГО"
    # Идемпотентность.
    assert assets_sync.ensure_backup_sources() == {"sec_added": 0, "news_added": 0,
                                                   "news_updated": 0}


def test_backup_news_query_updated_in_place(tmp_db):
    """При смене текста запроса Google News лента актива переписывается на месте,
    а не добавляется второй раз (иначе накапливались бы дубли лент)."""
    db.upsert_asset("ALUM", "LME Aluminium", "ASSET")
    old_url = ("https://news.google.com/rss/search?q=LME+Aluminium+futures+"
               "%28contract+OR+specification%29+when:3d&hl=en-US&gl=US&ceid=US:en")
    db.add_source("ALUM", old_url, kind="news", source_type="NEWS")
    report = assets_sync.ensure_backup_sources()
    assert report["news_updated"] == 1 and report["news_added"] == 0
    urls = [s["url"] for s in db.get_asset("ALUM")["sources"]
            if "news.google.com" in s["url"]]
    assert len(urls) == 1 and "margin" in urls[0], "лента одна и с новым запросом"
    assert assets_sync.ensure_backup_sources()["news_updated"] == 0


def test_per_company_sec_feed_sets_cik_from_url():
    from app import rss_monitor
    feed = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><title>6-K  - Report of foreign issuer [Rules 13a-16 and 15d-16]</title>
    <link href="https://www.sec.gov/Archives/edgar/data/1046179/000110465926000001/0001.htm"/>
    <updated>2026-08-18T10:00:00-04:00</updated></entry></feed>"""
    source = {"id": 9, "name": "SEC TSM", "type": "SEC", "subscribers": ["TSM"],
              "url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001046179&output=atom"}
    pubs = rss_monitor.parse_feed(feed, source)
    assert pubs[0]["sec_cik"] == "1046179"
    assert pubs[0]["form_type"] == "6-K"


def test_crypto_assets_sync_profile(tmp_db, tmp_path):
    md = tmp_path / "u.md"
    md.write_text("## BTC\n- **Базовый актив:** Индекс МосБиржи Биткоина (MOEXBTC)\n"
                  "- **Биржа первичного листинга:** MOEX\n- **Источники мониторинга:**\n"
                  "  - https://bitcoincore.org/en/rss.xml\n", encoding="utf-8")
    report = assets_sync.sync_from_md(md)
    assert report["assets_added"] == ["BTC"]
    a = db.get_asset("BTC")
    assert a["instrument_type"] == "CRYPTO"
    assert a["issuer_name"] == "Bitcoin" and a["underlying_ticker"] == "BTC"
    assert "Биткоин" in a["aliases"] and "MOEXBTC" in a["aliases"]
    assert "hard+fork" in assets_sync._news_query(a) and "Bitcoin" in assets_sync._news_query(a)
    assert assets_sync.sync_from_md(md)["aliases_added"] == [], "повторная синхронизация идемпотентна"


def test_crypto_matching_and_keywords(tmp_db):
    from app import matcher
    db.upsert_asset("BTC", "Индекс МосБиржи Биткоина (MOEXBTC)", "CRYPTO", aliases=["Биткоин"])
    db.set_asset_field("BTC", "issuer_name", "Bitcoin")
    db.set_asset_field("BTC", "underlying_ticker", "BTC")
    db.upsert_asset("SOL", "Индекс МосБиржи Соланы (MOEXSOL)", "CRYPTO", aliases=["Solana"])
    db.set_asset_field("SOL", "underlying_ticker", "SOL")
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    pub = {"title": "Bitcoin hard fork scheduled: node operators must upgrade before activation", "text": ""}
    assert matcher.has_corporate_keywords(pub)
    res = matcher.match_publication(pub, profiles)
    assert res and res[0].asset_code == "BTC" and res[0].confidence == "high"
    # «sol» без крипто-контекста — не Solana; с контекстом — да.
    assert matcher.match_assets({"title": "Costa del Sol tourism outage report", "text": ""}, profiles) == []
    assert matcher.match_assets({"title": "SOL network outage: Solana validators restart the chain", "text": ""},
                                profiles) == ["SOL"]


def test_json_announcements_parser():
    from app import html_monitor
    src = {"id": 7, "name": "binance.com", "type": "IR", "subscribers": ["BTC"],
           "url": "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1"}
    payload = ('{"data":{"catalogs":[{"articles":[{"id":1,"code":"abc123",'
               '"title":"Binance Will Delist TRX Trading Pairs on 2026-09-01","releaseDate":1756000000000}]}]}}')
    pubs = html_monitor.parse_links(payload, src)
    assert len(pubs) == 1
    assert pubs[0]["url"] == "https://www.binance.com/en/support/announcement/abc123"
    assert pubs[0]["published_dt"].year == 2025 and pubs[0]["subscribers"] == ["BTC"]


def test_us_stock_sync_fields(tmp_db, tmp_path):
    md = tmp_path / "u.md"
    md.write_text("## COIN\n- **Базовый актив:** Акции Coinbase Global, Inc. (COIN)\n"
                  "- **Эмитент:** Coinbase Global, Inc.\n- **Алиасы:** Coinbase\n- **CIK:** `1679788`\n"
                  "- **Биржа первичного листинга:** NASDAQ\n- **Источники мониторинга:**\n"
                  "  - https://www.nasdaq.com/market-activity/stocks/coin/press-releases\n", encoding="utf-8")
    assets_sync.sync_from_md(md)
    a = db.get_asset("COIN")
    assert a["instrument_type"] == "SHARE" and a["cik"] == "1679788"
    assert a["issuer_name"] == "Coinbase Global, Inc." and a["underlying_ticker"] == "COIN"
    assert "Coinbase" in a["aliases"]
    rep = assets_sync.ensure_backup_sources()
    urls = {s["url"] for s in db.get_asset("COIN")["sources"]}
    assert any("sec.gov" in u and "CIK=0001679788" in u for u in urls), "SEC-лента по CIK подключена"


def test_word_tickers_need_explicit_context(tmp_db):
    from app import matcher
    db.upsert_asset("COIN", "Акции Coinbase Global, Inc. (COIN)", "SHARE", aliases=["Coinbase"])
    db.set_asset_field("COIN", "issuer_name", "Coinbase Global, Inc.")
    db.set_asset_field("COIN", "underlying_ticker", "COIN")
    db.upsert_asset("APP", "Акции AppLovin Corporation (APP)", "SHARE", aliases=["AppLovin"])
    db.set_asset_field("APP", "underlying_ticker", "APP")
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    # Слово «coin» в крипто-контексте — не Coinbase; «app» — не AppLovin.
    assert matcher.match_assets({"title": "Bitcoin: the coin rallies as the crypto app market grows", "text": ""}, profiles) == []
    # Явный биржевой контекст — засчитывается.
    assert matcher.match_assets({"title": "Coinbase Global (NASDAQ: COIN) announces stock split", "text": ""}, profiles) == ["COIN"]
    assert matcher.match_assets({"title": "AppLovin announces tender offer for shares", "text": ""}, profiles) == ["APP"]


def test_commodity_profile_sets_issuer_and_aliases(tmp_db, tmp_path):
    """Имя товара совпадает с кодом контракта и как алиас терялось (UNIQUE NOCASE
    против kind='code'); профиль задаёт его как issuer_name — matcher видит «copper»."""
    md = tmp_path / "u.md"
    md.write_text("## COPPER\n- **Базовый актив:** LME Copper\n"
                  "- **Биржа первичного листинга:** London Metal Exchange\n"
                  "- **Алиасы:** Copper, LME Copper\n- **Источники мониторинга:**\n"
                  "  - https://news.google.com/rss/search?q=site:lme.com+when:7d&hl=en-US&gl=US&ceid=US:en\n",
                  encoding="utf-8")
    assets_sync.sync_from_md(md)
    a = db.get_asset("COPPER")
    assert a["instrument_type"] == "ASSET" and a["issuer_name"] == "Copper"
    assert "Copper" not in a["aliases"], "алиас, равный коду, в таблицу не попадает — поэтому нужен issuer"
    assert {"LME Copper", "Медь"} <= set(a["aliases"])
    q = assets_sync._news_query(a)
    assert "copper" in q and "LME" in q and "margin" in q
    assert assets_sync.sync_from_md(md)["aliases_added"] == []


def test_commodity_headlines_match_and_pass_keywords(tmp_db):
    from app import matcher
    for code, name in [("COPPER", "LME Copper"), ("GOLD", "LBMA gold"), ("NICKEL", "LME Nickel"),
                       ("BR, BRM", "ICE Brent Index, ICE Brent futures"), ("WTI", "CME Crude Oil futures")]:
        db.upsert_asset(code, name, "ASSET")
        prof = assets_sync.COMMODITY_PROFILES[code]
        db.set_asset_field(code, "issuer_name", prof["issuer"])
        for alias in prof["aliases"]:
            db.add_alias(code, alias)
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    cases = {
        "LME raises initial margin requirements for copper futures": "COPPER",
        "CME Group lowers gold futures margins by 8%": "GOLD",
        "LME circular: changes to nickel delivery rules": "NICKEL",
        "ICE Brent futures: expiry calendar amendment notice": "BR, BRM",
        "CME raises crude oil futures margin requirements": "WTI",
    }
    for title, expected in cases.items():
        pub = {"title": title, "text": "", "source_type": "NEWS", "subscribers": []}
        assert matcher.has_corporate_keywords(pub), title
        res = matcher.match_publication(pub, profiles)
        assert res and res[0].asset_code == expected and res[0].confidence in ("high", "medium"), title
    # Ценовая новость без признаков события отсеивается до сопоставления.
    assert not matcher.has_corporate_keywords({"title": "Copper price climbs on China demand", "text": ""})


def test_backup_sources_keep_shared_google_news_feed(tmp_db):
    """Общая лента методологии (site:lme.com на четыре металла) — не персональная
    резервная лента: она не переписывается запросом очередного металла, и каждый
    металл получает собственную ленту. Повторные старты ничего не меняют."""
    shared = "https://news.google.com/rss/search?q=site:lme.com+when:7d&hl=en-US&gl=US&ceid=US:en"
    for code, name in [("ALUM", "LME Aluminium"), ("COPPER", "LME Copper"),
                       ("ZINC", "LME Zinc"), ("NICKEL", "LME Nickel")]:
        db.upsert_asset(code, name, "ASSET")
        db.add_source(code, shared, kind="news", source_type="NEWS")
    report = assets_sync.ensure_backup_sources()
    assert report == {"sec_added": 0, "news_added": 4, "news_updated": 0}
    for code in ("ALUM", "COPPER", "ZINC", "NICKEL"):
        urls = [s["url"] for s in db.get_asset(code)["sources"]]
        assert shared in urls, f"{code}: общая лента LME потеряна"
        own = [u for u in urls if u != shared and "news.google.com" in u]
        assert len(own) == 1, code
        assert assets_sync.COMMODITY_PROFILES[code]["issuer"].lower() in own[0].lower(), code
    assert assets_sync.ensure_backup_sources() == {"sec_added": 0, "news_added": 0,
                                                   "news_updated": 0}
    assert db.source_subscribers(db.get_asset("ALUM")["sources"][0]["id"]) == \
        ["ALUM", "COPPER", "NICKEL", "ZINC"]


NEW_US_FUTURES = ("INTC MSTR CRWV CRCL BE ARM MRNA IREN AAOI NOW ADBE RDDT CIEN TEAM GTLB SNOW "
                  "CRDO ALAB SPOT TTWO U DUOL BIIB SHOP ABNB DDOG ON").split()


def test_new_us_futures_in_methodology():
    """27 акций под новые вечные фьючерсы МосБиржи (moex.com/n105658): у каждой —
    эмитент, тикер, CIK (лента SEC) и тип инструмента акции/АДР."""
    parsed = {a["code"]: a for a in assets_sync.parse_underlyings_md(MD)}
    for code in NEW_US_FUTURES:
        item = parsed[code]
        assert item["ticker"] == code and item["cik"] and item["issuer"], code
        assert assets_sync.infer_instrument_type(item["name"]) == ("ADR" if code == "ARM" else "SHARE"), code
        assert not any("nasdaq.com/market-activity" in u for u in item["sources"]), \
            f"{code}: страницы nasdaq.com отдают каркас без пресс-релизов"
    assert all(parsed[c]["sources"] for c in NEW_US_FUTURES if c != "MRNA")


def test_anthropic_in_methodology():
    """Anthropic выходит на Nasdaq (IPO, торги с 19.11.2026): тикер ANT, CIK из S-1."""
    ant = next(a for a in assets_sync.parse_underlyings_md(MD) if a["code"] == "ANT")
    assert ant["ticker"] == "ANT" and ant["cik"] == "2130357" and ant["issuer"] == "Anthropic, PBC"
    assert ant["exchange"] == "NASDAQ" and "Anthropic" in ant["aliases"]
    assert assets_sync.infer_instrument_type(ant["name"]) == "SHARE"
    assert ant["sources"] == ["https://www.anthropic.com/news"]


def test_ticker_field_sets_underlying_ticker(tmp_db, tmp_path):
    """Тикер, равный коду актива, как алиас теряется — поле «Тикер» задаёт его напрямую."""
    md = tmp_path / "u.md"
    md.write_text("## NOW\n- **Базовый актив:** Акции ServiceNow, Inc. (NOW)\n"
                  "- **Эмитент:** ServiceNow, Inc.\n- **Тикер:** NOW\n- **Алиасы:** ServiceNow\n"
                  "- **CIK:** `1373715`\n- **Источники мониторинга:**\n"
                  "  - https://newsroom.servicenow.com/rss/PressRelease.aspx?LanguageId=1\n", encoding="utf-8")
    assets_sync.sync_from_md(md)
    a = db.get_asset("NOW")
    assert a["underlying_ticker"] == "NOW" and a["cik"] == "1373715"
    q = assets_sync._news_query(a)
    assert "%22ServiceNow%22" in q and "+OR+NOW+" not in q, "тикер-слово не попадает в запрос Google News"


def test_word_tickers_of_new_us_futures(tmp_db):
    from app import matcher
    for code, name, alias in [("NOW", "ServiceNow, Inc.", "ServiceNow"), ("ON", "ON Semiconductor Corporation", "onsemi"),
                              ("U", "Unity Software Inc.", "Unity Software"), ("SNOW", "Snowflake Inc.", "Snowflake"),
                              ("SHOP", "Shopify Inc.", "Shopify"), ("ARM", "Arm Holdings plc", "Arm Holdings"),
                              ("ANT", "Anthropic, PBC", "Anthropic")]:
        db.upsert_asset(code, f"Акции {name} ({code})", "SHARE", aliases=[alias])
        db.set_asset_field(code, "issuer_name", name)
        db.set_asset_field(code, "underlying_ticker", code)
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    for title in ["Shares of tech stocks are now trading lower after split announcement",
                  "Heavy snow forces trading halt at regional exchange",
                  "Shop closures: retailer announces bankruptcy",
                  "Company's arm announces spin-off",
                  "U.S. announces new dividend tax rules",
                  "Investors should be on alert as the merger closes",
                  "Ant colony study: shares of food are split between workers"]:
        assert matcher.match_assets({"title": title, "text": ""}, profiles) == [], title
    assert matcher.match_assets({"title": "ServiceNow (NYSE: NOW) declares special dividend", "text": ""},
                                profiles) == ["NOW"]
    res = matcher.match_publication({"title": "onsemi (Nasdaq: ON) announces share repurchase", "text": ""}, profiles)
    assert res[0].asset_code == "ON" and res[0].confidence == "high", "явный «Nasdaq: ON» — полный вес"
    assert matcher.match_assets({"title": "Unity Software Inc. announces merger", "text": ""}, profiles) == ["U"]
    assert matcher.match_assets({"title": "Anthropic (Nasdaq: ANT) announces pricing of initial public offering",
                                 "text": ""}, profiles) == ["ANT"]


def test_every_asset_has_at_least_two_sources_after_startup(tmp_db):
    """Требование мониторинга: у каждого базового актива — не меньше двух включённых
    источников после стартовой синхронизации (методология + SEC по CIK + Google News
    + проверенные каналы из db.py). У новых акций США — ещё и официальная лента SEC."""
    from app import health
    db.seed_from_json(str(ROOT / "data" / "assets.json"), str(ROOT / "data" / "event_prompts.json"))
    assets_sync.sync_from_md(MD)
    assets_sync.ensure_backup_sources()
    db.init_db()  # подписки из db.py на активы, появившиеся при синхронизации
    health.rehabilitate_sources()
    assets = {a["code"]: a for a in db.list_assets()}
    thin = {c: len(a["sources"]) for c, a in assets.items() if len(a["sources"]) < 2}
    assert not thin, f"меньше двух источников: {thin}"
    for code in NEW_US_FUTURES:
        kinds = [s["kind"] for s in assets[code]["sources"]]
        assert "SEC" in kinds and len(kinds) >= 3, (code, kinds)
    # Moderna без собственной ленты — независимые агрегаторы сверх SEC и Google News.
    assert sum(k == "NEWS" for k in (s["kind"] for s in assets["MRNA"]["sources"])) >= 3
    # onsemi: корень IR-сайта (меню продуктов) заменён на RSS пресс-релизов.
    on_urls = [s["url"] for s in assets["ON"]["sources"]]
    assert "https://investor.onsemi.com/rss/news-releases.xml" in on_urls
    assert "https://investor.onsemi.com/" not in on_urls


def test_onsemi_root_page_migrates_to_rss(tmp_db):
    """Прод: в базе уже подписка на корень IR-сайта onsemi — при старте она переезжает
    на RSS, корень выключается."""
    from app import health
    db.upsert_asset("ON", "Акции ON Semiconductor Corporation (ON)", "SHARE")
    db.add_source("ON", "https://investor.onsemi.com/")
    db.add_source("ON", "https://investor.onsemi.com/rss/news-releases.xml")
    health.rehabilitate_sources()
    urls = [s["url"] for s in db.get_asset("ON")["sources"]]
    assert urls == ["https://investor.onsemi.com/rss/news-releases.xml"]


def test_sec_company_feed_uses_submissions_json():
    import json
    from app import rss_monitor
    source = {"id": 9, "name": "sec.gov", "type": "SEC", "subscribers": ["TSM"],
              "url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001046179"
                     "&type=&dateb=&owner=include&count=40&output=atom"}
    assert rss_monitor.sec_company_cik(source["url"]) == "1046179"
    assert rss_monitor.sec_company_cik(
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&output=atom") is None
    payload = {"cik": "1046179", "filings": {"recent": {
        "accessionNumber": ["0001046179-26-000801", "0001140361-26-000002"],
        "acceptanceDateTime": ["2026-11-13T11:02:30.000Z", "2026-11-12T20:00:00.000Z"],
        "filingDate": ["2026-11-13", "2026-11-12"],
        "form": ["6-K", "8-K"],
        "primaryDocDescription": ["6-K", ""],
        "items": ["", "3.01,9.01"]}}}
    pubs = rss_monitor.parse_sec_submissions(json.dumps(payload).encode(), source)
    assert len(pubs) == 2
    first, second = pubs
    # Та же ссылка на индекс подачи, что в Atom-ленте, — дедупликация не ломается.
    assert first["url"] == ("https://www.sec.gov/Archives/edgar/data/1046179/"
                            "000104617926000801/0001046179-26-000801-index.htm")
    assert first["title"] == "6-K - Report of foreign issuer [Rules 13a-16 and 15d-16]"
    assert first["sec_cik"] == "1046179" and first["form_type"] == "6-K"
    assert first["published_dt"].isoformat() == "2026-11-13T11:02:30+00:00"
    assert second["title"] == "8-K - Current report"
    assert "Notice of Delisting" in second["text"]


def test_sec_company_feed_falls_back_to_atom(monkeypatch):
    import asyncio
    from app import fetcher, rss_monitor
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><title>8-K  - Current report</title>
    <link href="https://www.sec.gov/Archives/edgar/data/1046179/000110465926000001/x-index.htm"/>
    <updated>2026-11-13T10:00:00-04:00</updated></entry></feed>"""
    requested = []

    async def fake_fetch(client, source):
        requested.append(source["url"])
        if "data.sec.gov" in source["url"]:
            raise TimeoutError("json down")
        return atom

    monkeypatch.setattr(fetcher, "fetch", fake_fetch)
    source = {"id": 9, "name": "sec.gov", "type": "SEC", "subscribers": ["TSM"],
              "url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001046179&output=atom"}
    pubs = asyncio.run(rss_monitor._fetch_sec_company(None, source, "1046179"))
    assert requested[0] == "https://data.sec.gov/submissions/CIK0001046179.json"
    assert requested[1] == source["url"]
    assert pubs[0]["form_type"] == "8-K" and pubs[0]["sec_cik"] == "1046179"


def test_news_query_strips_russian_prefix_and_share_class_suffix():
    from urllib.parse import unquote_plus
    from app import assets_sync as sync_mod
    asml = {"code": "ASML", "name": "Депозитарные расписки на акции ASML Holding",
            "instrument_type": "ADR", "underlying_ticker": "ASML"}
    xiaomi = {"code": "XIA", "name": "Xiaomi Corporation – W", "instrument_type": "SHARE"}
    adr = {"code": "BABA", "name": "Американские депозитарные расписки на акции Alibaba Group",
           "instrument_type": "ADR"}
    assert unquote_plus(sync_mod._news_query(asml)).startswith('"ASML Holding" OR ASML ')
    assert unquote_plus(sync_mod._news_query(xiaomi)).startswith('"Xiaomi Corporation" ')
    assert unquote_plus(sync_mod._news_query(adr)).startswith('"Alibaba Group" ')


def test_grain_futures_sync_and_match(tmp_db):
    """SOYBEAN и CORN (зерновые МосБиржи на фьючерсы CBOT): профиль товара,
    общая лента уведомлений CME на оба актива, сопоставление уведомления CME."""
    from app import matcher
    assets_sync.sync_from_md(MD)
    assets_sync.ensure_backup_sources()
    soy, corn = db.get_asset("SOYBEAN"), db.get_asset("CORN")
    assert soy["instrument_type"] == "ASSET" and soy["issuer_name"] == "Soybean"
    assert corn["issuer_name"] == "Corn"
    notices = [s for s in db.list_source_defs() if "site:cmegroup.com/notices" in s["url"]]
    assert len(notices) == 1, "одна лента уведомлений CME на оба актива"
    for a in (soy, corn):
        urls = {s["url"] for s in a["sources"]}
        assert notices[0]["url"] in urls
        assert any("cmegroup.com/markets/agriculture" in u for u in urls)
        assert any("news.google.com" in u and "CBOT" in u for u in urls), "резервная лента Google News"
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    pub = {"title": "Resetting of Price Limits for Corn and Soybean Futures - CME Group", "text": ""}
    assert set(matcher.match_assets(pub, profiles)) >= {"SOYBEAN", "CORN"}
    pub = {"title": "Soybeans margin increase effective December 18 - CME Group", "text": ""}
    assert "SOYBEAN" in matcher.match_assets(pub, profiles)


# --- Биржевые площадки (VENUE): общебиржевые изменения CME ----------------------

CME_ARTICLE_TITLE = "Update to Our Market Data Online Access Policy - CME Group"


def _cme_setup():
    """Методология (реальный файл) + площадка CME; профили matcher и лента статей CME."""
    from app import matcher
    assets_sync.sync_from_md(ROOT / "underlyings_sources.md")
    assets_sync.ensure_backup_sources()   # тот же порядок, что при старте (main.post_init)
    assets_sync.ensure_venues()
    cme = db.get_asset("CME")
    articles = next(s for s in cme["sources"] if "cmegroup.com/articles" in s["url"])
    profiles = matcher.build_profiles(db.list_assets(enabled_only=True))
    return cme, articles, profiles


def _venue_pub(source, title, text="", **extra):
    return {"url": f"https://news.google.com/rss/articles/{abs(hash(title))}", "title": title,
            "text": text, "source": source["name"], "source_id": source["id"],
            "source_type": source["kind"], "subscribers": db.source_subscribers(source["id"]),
            **extra}


def test_ensure_venues_creates_cme_with_feeds_and_dependents(tmp_db):
    cme, articles, _ = _cme_setup()
    assert cme["instrument_type"] == "VENUE"
    urls = [s["url"] for s in cme["sources"]]
    # Только серверы Google: cmegroup.com закрыт Akamai для дата-центров.
    assert len(urls) == 4 and all(u.startswith(("https://news.google.com/", "http://feeds.feedburner.com/"))
                                  for u in urls)
    assert all(s["kind"] == "EXCHANGE" and s["name"].startswith("CME Group — ") for s in cme["sources"])
    assert db.source_subscribers(articles["id"]) == ["CME"], "лента — собственная лента площадки"
    # Зависимые активы: биржа CME или официальный источник на cmegroup.com; не LME/ICE.
    for code in ("WTI", "NG, NGM", "GOLD", "SILV", "PLT", "PLD", "SOYBEAN", "CORN"):
        assert code in cme["name"], code
    for code in ("COPPER", "BR, BRM", "SUGR", "TTF"):
        assert f" {code}," not in cme["name"] and not cme["name"].endswith(f" {code})"), code
    # Идемпотентно; отключённая вручную площадка не включается обратно.
    with db.connect() as conn:
        conn.execute("UPDATE assets SET enabled=0 WHERE code='CME'")
    assert assets_sync.ensure_venues() == {"venues_added": [], "sources_added": 0}
    assert not db.get_asset("CME")["enabled"]
    # Площадке не нужны резервные Google News/Tavily-ленты по её имени.
    assets_sync.ensure_backup_sources()
    assert len(db.get_asset("CME")["sources"]) == 4


def test_cme_market_data_policy_article_reaches_llm_as_venue_event(tmp_db):
    """Регресс: статья CME о рыночных данных (12.12.2026) не называет ни одного товара
    и не содержала корпоративных терминов — сервис её не видел вовсе."""
    from app import matcher
    _, articles, profiles = _cme_setup()
    pub = _venue_pub(articles, CME_ARTICLE_TITLE, "Update to Our Market Data Online Access Policy CME Group")
    assert matcher.keyword_gate(pub, profiles)
    res = matcher.match_publication(pub, profiles)
    assert [r.asset_code for r in res if r.confidence in ("high", "medium")] == ["CME"]
    kept = matcher.filter_publications([pub], profiles, lookback_days=3)
    assert len(kept) == 1 and kept[0]["asset_codes"] == ["CME"]


def test_cme_notice_naming_our_contract_goes_to_contract_not_venue(tmp_db):
    from app import matcher
    cme, _, profiles = _cme_setup()
    ser = next(s for s in cme["sources"] if "SerAdvisories" in s["url"])
    pub = _venue_pub(ser, "Eligibility of Trading at Marker (TAM) Based on Additional Marker "
                          "Prices for the Light Sweet Crude Oil Futures Contract")
    codes = [r.asset_code for r in matcher.match_publication(pub, profiles)
             if r.confidence in ("high", "medium")]
    assert "WTI" in codes and "CME" not in codes
    # Общебиржевое изменение сборов — площадке.
    fees = _venue_pub(ser, "CME/CBOT/NYMEX/COMEX Exchange Transaction Fee Amendments Effective February 1, 2027")
    assert matcher.keyword_gate(fees, profiles)
    assert [r.asset_code for r in matcher.match_publication(fees, profiles)
            if r.confidence in ("high", "medium")] == ["CME"]


def test_venue_not_matched_outside_its_feeds_or_without_signals(tmp_db):
    from app import matcher
    _, articles, profiles = _cme_setup()
    # Аналитика из ленты статей CME: признаков изменения нет — до LLM не доходит.
    commentary = _venue_pub(articles, "Five Things to Watch in Fixed-Income Markets in 2027 - CME Group")
    assert not matcher.keyword_gate(commentary, profiles)
    # Та же статья о рыночных данных в чужой ленте (Google News золота) — не площадке.
    gold_feed = next(s for s in db.get_asset("GOLD")["sources"] if "news.google.com" in s["url"])
    foreign = _venue_pub(gold_feed, CME_ARTICLE_TITLE)
    assert "CME" not in [r.asset_code for r in matcher.match_publication(foreign, profiles)]
    # 8-K самой CME Group Inc. (дивиденд, отчётность) — не изменение условий торгов.
    sec = {"title": "8-K - CME GROUP INC. (0001156375) (Filer)", "text": "dividend",
           "sec_filer": "CME GROUP INC.", "sec_cik": "1156375", "form_type": "8-K",
           "source_type": "SEC", "subscribers": []}
    assert "CME" not in [r.asset_code for r in matcher.match_publication(sec, profiles)]


def test_exchange_policy_change_is_accepted_event_type():
    from app import formatters, llm, monitor
    assert "exchange_policy_change" in llm.EVENT_TYPES
    assert "exchange_policy_change" in llm.PROMPT_HEADER and "VENUE" in llm.PROMPT_HEADER
    assert formatters.event_type_ru("exchange_policy_change").startswith("Изменение правил биржи")
    ok, reason = monitor.classification_ok({
        "is_event": True, "about_asset": True, "event_type": "exchange_policy_change",
        "confidence": 0.9, "status": "confirmed", "publication_date": None})
    assert ok, reason


def test_venue_policy_changes_dedup_by_effective_date(tmp_db):
    """Сборы с 01.02 и политика рыночных данных с 12.12 — разные события площадки
    (обычное окно 14 дн. по типу заглушило бы второе); SER и Clearing Advisory
    об одном изменении сборов — повтор."""
    from app import monitor
    db.upsert_asset("CME", "CME Group", "VENUE")

    def ev(title, effective):
        return monitor._normalize_event("CME", {
            "event_type": "exchange_policy_change", "title": title, "summary": title,
            "effective_date": effective, "confidence": 0.9, "status": "confirmed",
            "sources": [{"name": "CME", "url": f"https://example.test/{abs(hash(title))}"}]})

    fees = ev("CME/CBOT/NYMEX/COMEX Exchange Transaction Fee Amendments", "2027-02-01")
    assert not monitor.is_semantic_duplicate(fees)
    db.save_event(fees)
    market_data = ev("Update to Our Market Data Online Access Policy", "2026-12-12")
    assert not monitor.is_semantic_duplicate(market_data)
    db.save_event(market_data)
    assert monitor.is_semantic_duplicate(ev("Exchange Fee Amendments (Clearing Advisory)", "2027-02-01"))
    # Маржа площадки (Gemini относит её к margin_change): изменения на разные даты — разные.
    for title, effective, dup in [("Performance Bond: Agriculture, Energy", "2026-12-11", False),
                                  ("Performance Bond: Energy, Metals", "2026-12-18", False),
                                  ("Performance Bond: Energy, Metals (repeat)", "2026-12-18", True)]:
        e = monitor._normalize_event("CME", {"event_type": "margin_change", "title": title,
                                             "effective_date": effective,
                                             "sources": [{"name": "x", "url": f"https://example.test/{title}"}]})
        assert monitor.is_semantic_duplicate(e) is dup, title
        db.save_event(e)
    # Остальные типы — прежнее правило: тот же тип по активу в окне — повтор.
    db.upsert_asset("WTI", "CME Crude Oil futures", "ASSET")
    m1 = monitor._normalize_event("WTI", {"event_type": "margin_change", "title": "a", "effective_date": "2027-01-05",
                                         "sources": [{"name": "x", "url": "https://example.test/a"}]})
    db.save_event(m1)
    m2 = monitor._normalize_event("WTI", {"event_type": "margin_change", "title": "b", "effective_date": "2027-03-01",
                                         "sources": [{"name": "x", "url": "https://example.test/b"}]})
    assert monitor.is_semantic_duplicate(m2)
