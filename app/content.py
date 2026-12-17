"""Полный текст публикаций биржевой площадки (CME) перед классификацией.

Ленты площадки дают только заголовок: Google News — заголовок и издание, FeedBurner
CME — пустое описание, а страница уведомления — лишь обёртка над PDF. По заголовку
«Update to Our Market Data Online Access Policy» Gemini не видит ни дат, ни того,
что расчётные цены и фиксинги уходят за регистрацию; по «Exchange Transaction Fee
Amendments» — что сборы меняются только для индексов и FX, а не для наших товаров.

Поэтому публикации, дошедшие до Gemini с кандидатом-площадкой (их единицы в сутки,
после keyword-фильтра), дополняются текстом первоисточника:
  1. адрес: у FeedBurner — прямая ссылка на cmegroup.com; у Google News ссылка
     непрозрачная — настоящий адрес ищется по заголовку в карте сайта CME
     (rapidfuzz), после загрузки заголовок страницы сверяется с заголовком ленты;
  2. текст: <main> страницы без меню и дисклеймера; если это обёртка уведомления —
     PDF из /content/dam/cmegroup/notices/ (pypdf).
Сбой не останавливает классификацию: публикация уходит в Gemini с заголовком,
администратор получает предупреждение о недоступности текстов.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from app import fetcher, health

log = logging.getLogger(__name__)

# Столько символов текста первоисточника уходит в Gemini (обычной публикации — 1200).
CONTENT_TEXT_LIMIT = 6000
PDF_MAX_PAGES = 8
SITEMAP_TTL = 6 * 3600
# Порог совпадения заголовка ленты с адресом из карты сайта и с заголовком страницы.
MIN_URL_SCORE = 90
MIN_TITLE_SCORE = 85
_MIN_TEXT_LEN = 200


@dataclass(frozen=True)
class SiteConfig:
    domain: str
    sitemap: str
    sitemap_prefix: str          # адреса статей в карте сайта
    publisher_suffix: str        # «… - CME Group» в заголовках Google News
    pdf_re: re.Pattern           # PDF уведомления в коде страницы-обёртки
    cut_markers: tuple[str, ...]  # с этих фраз начинается шаблонный подвал


SITES = {
    "CME": SiteConfig(
        domain="cmegroup.com",
        sitemap="https://www.cmegroup.com/sitemap.xml",
        sitemap_prefix="https://www.cmegroup.com/articles/",
        publisher_suffix="CME Group",
        pdf_re=re.compile(r"/content/dam/cmegroup/notices/[^\"'\s<>\\]+?\.pdf", re.I),
        cut_markers=("All examples in this report are hypothetical",
                     "CME Group is the world’s leading derivatives marketplace",
                     "CME Group is the world's leading derivatives marketplace"),
    ),
}

_sitemaps: dict[str, tuple[float, list[str]]] = {}
_WORDS_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> str:
    return " ".join(_WORDS_RE.findall((text or "").lower().replace("&", " and ")))


def clean_title(title: str, site: SiteConfig) -> str:
    """Заголовок без «- CME Group» (так Google News подписывает издание)."""
    return re.sub(rf"\s+[-–—|]\s+{re.escape(site.publisher_suffix)}\s*$", "", title or "").strip()


def _host_matches(url: str, domain: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == domain or host.endswith("." + domain)


def parse_sitemap(xml: str, prefix: str) -> list[str]:
    return [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml) if u.startswith(prefix)]


def best_sitemap_url(title: str, urls: list[str]) -> tuple[str | None, float]:
    """Адрес из карты сайта, чей slug лучше всего совпадает с заголовком.
    token_set_ratio даёт 100 и подмножеству слов («webinar-…» против «…»),
    поэтому при равенстве решает обычное сходство строк."""
    target = _words(title)
    if not target:
        return None, 0.0
    best, best_key = None, (0.0, 0.0)
    for u in urls:
        slug = _words(u.rstrip("/").rsplit("/", 1)[-1].removesuffix(".html"))
        key = (fuzz.token_set_ratio(target, slug), fuzz.ratio(target, slug))
        if key > best_key:
            best, best_key = u, key
    return (best, best_key[0]) if best_key[0] >= MIN_URL_SCORE else (None, best_key[0])


def extract_html(raw: bytes, url: str, site: SiteConfig) -> tuple[str, str, str | None]:
    """(заголовок страницы, основной текст, адрес PDF уведомления или None)."""
    html = raw.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:title"})
    page_title = (og.get("content") if og else None) or (soup.title.get_text() if soup.title else "")
    root = soup.find("main") or soup.body or soup
    for tag in root(["script", "style", "noscript", "nav", "header", "footer", "form",
                     "button", "svg", "iframe"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", root.get_text(" ")).strip()
    for marker in site.cut_markers:
        cut = text.find(marker)
        if cut > 0:
            text = text[:cut].rstrip()
    pdf = site.pdf_re.search(html)
    soup.decompose()
    return (" ".join(page_title.split()), text,
            urljoin(url, pdf.group(0)) if pdf else None)


def extract_pdf(raw: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(raw))
    parts = [(page.extract_text() or "") for page in reader.pages[:PDF_MAX_PAGES]]
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


async def _get(client: httpx.AsyncClient, url: str, name: str) -> bytes:
    return await fetcher.fetch(client, {"url": url, "name": name, "type": "EXCHANGE"})


async def _sitemap(client: httpx.AsyncClient, site: SiteConfig) -> list[str]:
    cached = _sitemaps.get(site.sitemap)
    if cached and time.monotonic() - cached[0] < SITEMAP_TTL:
        return cached[1]
    raw = await _get(client, site.sitemap, f"{site.domain} sitemap")
    urls = await fetcher.parse_in_thread(
        parse_sitemap, raw.decode("utf-8", errors="replace"), site.sitemap_prefix)
    del raw
    if not urls:
        raise ValueError(f"в карте сайта {site.sitemap} нет адресов {site.sitemap_prefix}")
    _sitemaps[site.sitemap] = (time.monotonic(), urls)
    return urls


async def fetch_content(client: httpx.AsyncClient, pub: dict, site: SiteConfig) -> tuple[str, str]:
    """(адрес первоисточника, текст). Бросает исключение, если текст не получен."""
    title = clean_title(pub.get("title", ""), site)
    url = (pub.get("url") or "").strip()
    from_index = not _host_matches(url, site.domain)
    if from_index:
        url, score = best_sitemap_url(title, await _sitemap(client, site))
        if not url:
            raise LookupError(f"адрес не найден в карте сайта (лучшее совпадение {score:.0f})")
    url = url.split("?", 1)[0]            # utm-метки FeedBurner
    raw = await _get(client, url, f"{site.domain} page")
    page_title, text, pdf = await fetcher.parse_in_thread(extract_html, raw, url, site)
    del raw
    if from_index:
        score = fuzz.token_set_ratio(_words(title), _words(clean_title(page_title, site)))
        if score < MIN_TITLE_SCORE:
            raise LookupError(f"страница {url} — «{page_title[:80]}», а не «{title[:80]}»")
    if pdf:
        # Страница уведомления — обёртка: «TO VIEW A PDF … CLICK ON THE LINK BELOW» или
        # «…products listed in the advisory at the link below» (ставки маржи — только в PDF).
        try:
            raw = await _get(client, pdf, f"{site.domain} pdf")
            pdf_text = await fetcher.parse_in_thread(extract_pdf, raw)
            del raw
        except Exception as exc:
            if len(text) < _MIN_TEXT_LEN:
                raise
            log.info("PDF уведомления %s не прочитан (%s: %s) — беру текст страницы",
                     pdf, type(exc).__name__, exc)
        else:
            text, url = f"{text} {pdf_text}".strip(), pdf
    if len(text) < _MIN_TEXT_LEN:
        raise ValueError(f"на странице {url} нет текста ({len(text)} симв.)")
    return url, text


def _site_for(pub: dict) -> tuple[str, SiteConfig] | None:
    """Площадка-кандидат публикации (ключи SITES — коды площадок из VENUE_PROFILES)."""
    code = next((c for c in pub.get("asset_codes") or [] if c in SITES), None)
    return (code, SITES[code]) if code else None


def has_targets(pubs: list[dict]) -> bool:
    return any(_site_for(p) for p in pubs)


async def enrich(client: httpx.AsyncClient, pubs: list[dict]) -> dict:
    """Дополняет текстом первоисточника публикации с кандидатом-площадкой (на месте):
    text — до CONTENT_TEXT_LIMIT символов, text_limit — для промпта, url — адрес
    первоисточника вместо непрозрачной ссылки Google News (уходит в уведомление)."""
    targets = [(p, s) for p in pubs if (s := _site_for(p))]
    report = {"attempted": len(targets), "enriched": 0, "failed": 0}
    if not targets:
        return report

    async def one(pub: dict, code: str, site: SiteConfig) -> bool:
        try:
            url, text = await fetch_content(client, pub, site)
        except Exception as exc:
            log.warning("Текст публикации «%.80s» (%s) не получен: %s: %s",
                        pub.get("title"), code, type(exc).__name__, exc)
            pub["content_error"] = f"{type(exc).__name__}: {exc}"[:200]
            return False
        pub["url"] = url
        pub["text"] = text[:CONTENT_TEXT_LIMIT]
        pub["text_limit"] = CONTENT_TEXT_LIMIT
        return True

    results = await asyncio.gather(*(one(p, code, site) for p, (code, site) in targets))
    report["enriched"] = sum(results)
    report["failed"] = len(results) - report["enriched"]
    log.info("Тексты первоисточников площадок: %d из %d", report["enriched"], len(targets))
    key = "content:venue"
    if report["failed"] and not report["enriched"]:
        reason = next((p.get("content_error") for p, _ in targets if p.get("content_error")), "")
        alert = health.report(
            "source", key,
            f"Тексты публикаций биржевой площадки (CME) недоступны: {report['failed']} шт. "
            f"ушли в Gemini только с заголовком — без дат и деталей. Последняя ошибка: {reason}",
            severity="warning")
        if alert:
            health.pending_alerts.append(alert)
    elif report["enriched"]:
        info = health.resolve("source", key)
        if info:
            health.pending_resolved.append(info)
    return report
