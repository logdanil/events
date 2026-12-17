"""Текст первоисточника для публикаций площадки CME (app/content.py).
Страницы-фикстуры повторяют разметку cmegroup.com: меню и подвал вне <main>,
дисклеймер в конце статьи, PDF уведомления — только в коде страницы-обёртки."""
from __future__ import annotations

import httpx
import pytest

from app import content, fetcher, health, llm

ARTICLE_URL = "https://www.cmegroup.com/articles/2026/update-to-our-market-data-online-access-policy.html"
GN_URL = "https://news.google.com/rss/articles/CBMilAFBVV95cUxQ?oc=5"
SER_URL = "https://www.cmegroup.com/notices/ser/2026/12/ser-9884.html?source=rss"
SER_PDF = "https://www.cmegroup.com/content/dam/cmegroup/notices/ser/2026/12/ser9884.pdf"

SITEMAP = """<?xml version="1.0"?><urlset>
<url><loc>https://www.cmegroup.com/articles/2026/ai-energy-and-the-economics-of-compute.html</loc></url>
<url><loc>https://www.cmegroup.com/articles/2026/update-to-our-market-data-online-access-policy.html</loc></url>
<url><loc>https://www.cmegroup.com/articles/2026/single-stock-futures-for-active-traders.html</loc></url>
<url><loc>https://www.cmegroup.com/articles/videos/2026/webinar-single-stock-futures-for-active-traders.html</loc></url>
<url><loc>https://www.cmegroup.com/markets/energy.html</loc></url>
</urlset>"""

ARTICLE_HTML = """<html><head><title>Update to Our Market Data Online Access Policy - CME Group</title>
<meta property="og:title" content="Update to Our Market Data Online Access Policy"></head>
<body><nav>Real-time market data Stream live futures DATAMINE Advisories</nav>
<main id="main-content"><div class="article-header"><h1>Update to Our Market Data Online Access Policy</h1>
<div class="cmp-text"><p>Effective December 12, 2026, 10-minute delayed pricing will no longer be available to
logged-out visitors on cmegroup.com and the CME Group app.</p>
<p>End-of-day market statistics will remain frozen at the prior trading day's values until 7:00 a.m. CT on the
next business day. This applies to daily, preliminary and final settlement prices.</p>
<p>To view fixing prices, markers and final settlements you will need to log in.</p>
<p>Effective January 1, 2027, Preliminary Daily Bulletins will be published by approximately 7:00 a.m. CT,
followed by Final Daily Bulletins at 10:00 a.m. CT.</p></div></div>
<p>All examples in this report are hypothetical interpretations of situations. CME Group is the world's leading
derivatives marketplace.</p></main>
<footer>© 2026 CME Group Inc. Privacy Notice</footer></body></html>"""

SER_HTML = """<html><head><title>CME/CBOT/NYMEX/COMEX Exchange Transaction Fee Amendments - CME Group</title></head>
<body><nav>Menu</nav><main id="main-content"><p>TO VIEW A PDF OF SER-9884 PLEASE CLICK ON THE LINK BELOW:</p></main>
<script>window.notice = {"pdf": "/content/dam/cmegroup/notices/ser/2026/12/ser9884.pdf"};</script>
<a href="/files/terms-of-use.pdf">Terms</a></body></html>"""

SER_TEXT = ("Special Executive Report SER 9884 Effective February 1, 2027 CME CBOT NYMEX and COMEX will amend "
            "transaction fees. Member and Non-Member Transaction Fees for CME COMMODITY INDEX FUTURES will be "
            "adjusted. Non-Member Transaction Fees for CME EQUITY OPTIONS and CME FX FUTURES will be adjusted.")


def make_pdf(text: str) -> bytes:
    """Минимальный PDF с одной строкой текста (Helvetica) — для pypdf."""
    stream = f"BT /F1 10 Tf 20 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 2000 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj".encode() + body + b"endobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


@pytest.fixture
def site(monkeypatch):
    """Подменяет загрузку: адрес → байты; записывает, что запрашивалось."""
    pages = {"https://www.cmegroup.com/sitemap.xml": SITEMAP.encode(), ARTICLE_URL: ARTICLE_HTML.encode(),
             SER_URL.split("?")[0]: SER_HTML.encode(), SER_PDF: make_pdf(SER_TEXT)}
    requested: list[str] = []

    async def fake_fetch(client, source):
        requested.append(source["url"])
        if source["url"] not in pages:
            raise httpx.HTTPStatusError("HTTP 403", request=httpx.Request("GET", source["url"]),
                                        response=httpx.Response(403))
        return pages[source["url"]]

    monkeypatch.setattr(fetcher, "fetch", fake_fetch)
    content._sitemaps.clear()
    health.pending_alerts.clear()
    health.pending_resolved.clear()
    yield pages, requested
    # Общие очереди оповещений не должны утекать в другие тесты (рассылки администратору).
    health.pending_alerts.clear()
    health.pending_resolved.clear()
    content._sitemaps.clear()


def _pub(url, title, codes=("CME",)):
    return {"url": url, "title": title, "text": title, "asset_codes": list(codes)}


async def test_google_news_article_gets_source_text_and_real_url(tmp_db, site):
    pub = _pub(GN_URL, "Update to Our Market Data Online Access Policy - CME Group")
    report = await content.enrich(None, [pub])
    assert report == {"attempted": 1, "enriched": 1, "failed": 0}
    assert pub["url"] == ARTICLE_URL, "в уведомление уходит адрес статьи, а не ссылка Google News"
    for fact in ("December 12, 2026", "7:00 a.m. CT", "final settlements", "January 1, 2027"):
        assert fact in pub["text"], fact
    assert "DATAMINE" not in pub["text"] and "Privacy Notice" not in pub["text"]
    assert "hypothetical" not in pub["text"], "шаблонный дисклеймер обрезан"
    # Gemini получает текст целиком, а не первые 1200 символов описания ленты.
    item = llm.prompt_item({"index": 0, **pub, "text": pub["text"] * 20})
    assert len(item["text"]) == content.CONTENT_TEXT_LIMIT
    assert "url" in item and item["url"] == ARTICLE_URL


async def test_notice_wrapper_page_reads_pdf(tmp_db, site):
    pub = _pub(SER_URL, "CME/CBOT/NYMEX/COMEX Exchange Transaction Fee Amendments Effective February 1, 2027")
    await content.enrich(None, [pub])
    assert pub["url"] == SER_PDF
    assert "COMMODITY INDEX FUTURES" in pub["text"] and "FX FUTURES" in pub["text"]
    _, requested = site
    assert "https://www.cmegroup.com/sitemap.xml" not in requested, "у FeedBurner адрес прямой"
    assert all("utm" not in u and "source=rss" not in u for u in requested)


async def test_wrong_page_is_rejected_and_pub_keeps_title(tmp_db, site):
    pages, _ = site
    pages[ARTICLE_URL] = ARTICLE_HTML.replace(
        "Update to Our Market Data Online Access Policy", "Platinum Industrial Demand Diversity").encode()
    pub = _pub(GN_URL, "Update to Our Market Data Online Access Policy - CME Group")
    report = await content.enrich(None, [pub])
    assert report["failed"] == 1 and pub["url"] == GN_URL and "text_limit" not in pub
    assert "Platinum" in pub["content_error"]


async def test_only_venue_candidates_are_fetched(tmp_db, site):
    _, requested = site
    pubs = [_pub(GN_URL, "CME raises gold margins", codes=("GOLD",)),
            _pub("https://www.reuters.com/x", "Something", codes=())]
    assert (await content.enrich(None, pubs))["attempted"] == 0
    assert requested == []


async def test_blocked_site_alerts_admin_and_classification_continues(tmp_db, site):
    pages, _ = site
    pages.clear()     # cmegroup.com отвечает 403 на всё
    pub = _pub(SER_URL, "CME/CBOT/NYMEX/COMEX Exchange Transaction Fee Amendments")
    report = await content.enrich(None, [pub])
    assert report == {"attempted": 1, "enriched": 0, "failed": 1}
    assert pub["title"] and pub["url"] == SER_URL
    assert health.pending_alerts and "только с заголовком" in health.pending_alerts[0]["message"]


def test_sitemap_match_prefers_exact_slug_and_rejects_weak():
    urls = content.parse_sitemap(SITEMAP, "https://www.cmegroup.com/articles/")
    assert len(urls) == 4, "только /articles/"
    url, score = content.best_sitemap_url("Single Stock Futures for Active Traders", urls)
    # Оба slug дают token_set 100 («webinar-…» — надмножество): выигрывает точный.
    assert url.endswith("/2026/single-stock-futures-for-active-traders.html") and score == 100
    assert content.best_sitemap_url("Five Things to Watch in Fixed-Income Markets", urls)[0] is None
    assert content.clean_title("AI, Energy and the Economics of Compute - CME Group",
                               content.SITES["CME"]) == "AI, Energy and the Economics of Compute"


async def test_margin_advisory_wrapper_appends_pdf_rates(tmp_db, site):
    """«Performance Bond Requirements»: страница — абзац «products listed in the advisory at
    the link below» (длиннее порога), сами ставки — только в PDF."""
    pages, _ = site
    page = "https://www.cmegroup.com/notices/clearing/2026/12/26-416.html"
    pdf = "https://www.cmegroup.com/content/dam/cmegroup/notices/clearing/2026/12/chadv26-416.pdf"
    intro = ("As per the normal review of market volatility to ensure adequate collateral coverage, the Clearing "
             "House Risk Management staff approved the performance bond requirements for the following products "
             "listed in the advisory at the link below. The rates will be effective after the close of business "
             "on December 11, 2026.")
    pages[page] = (f'<html><head><title>Performance Bond Requirements - CME Group</title></head><body>'
                   f'<main><p>{intro}</p></main><script>x="{pdf[len("https://www.cmegroup.com"):]}"</script>'
                   f'</body></html>').encode()
    pages[pdf] = make_pdf("Energy NYMEX CL Crude Oil Maintenance current 5500 new 6000 Initial 6600")
    pub = _pub(page + "?utm_medium=rss", "Performance Bond Requirements: Agriculture, Energy Margins")
    await content.enrich(None, [pub])
    assert "December 11, 2026" in pub["text"] and "CL Crude Oil" in pub["text"] and "6000" in pub["text"]
    assert pub["url"] == pdf
    # PDF недоступен — остаётся содержательный текст страницы.
    del pages[pdf]
    pub = _pub(page, "Performance Bond Requirements: Agriculture, Energy Margins")
    await content.enrich(None, [pub])
    assert pub["text"] == intro and pub["url"] == page
