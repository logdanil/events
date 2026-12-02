"""Корпоративные события российских эмитентов — только для календаря дашборда.

Отдельный от основного конвейера путь: своя лента, свой словарь эмитентов и свой
кэш просмотренных ссылок. Ничего не рассылается: события сразу помечаются
доставленными (sent_at), а их коды с префиксом RU: исключены из выдачи бота,
дневного отчёта и почты (db.CALENDAR_ONLY_PREFIX). В дашборд они уходят
вместе с остальными (dashboard.build_snapshot).

Почему отдельно. Основной матчер рассчитан на английские тексты и связан с
Tavily, отчётами и диагностикой: 65 российских компаний попали бы туда все сразу.
Здесь же одна лента «Новости компаний» Финама (~30 публикаций в день) проходит
бесплатные фильтры — признак корпоративного действия и название эмитента по основе
слова — и только совпавшие уходят в ту же модель батчами: несколько публикаций в день.

Коды эмитентов: RU:<тикер обыкновенной акции МосБиржи>; tickers — все бумаги эмитента,
по ним дашборд находит фьючерсы (базовый актив SBER.ME, SBERP.ME…).
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from app import credit, db, fetcher, rss_monitor
from app.llm import LLMUsage, classify_publications

log = logging.getLogger(__name__)

PREFIX = db.CALENDAR_ONLY_PREFIX
FEEDS = [
    {"id": None, "name": "Финам: новости компаний", "type": "NEWS",
     "url": "https://www.finam.ru/analysis/conews/rsspoint/"},
]
LOOKBACK_DAYS = 3
SEEN_DAYS = 30
# Повтор события того же типа и статуса по эмитенту в этом окне — пересказ.
# Статус в ключе: рекомендация совета директоров (preliminary) и решение собрания
# (confirmed) — разные события.
DEDUP_DAYS = 14

# Признаки корпоративного действия (основы слов; текст в нижнем регистре, ё → е).
KEYWORDS = re.compile(r"(?<!\w)(?:" + "|".join([
    r"дивиденд", r"отсечк", r"закрыти\w* реестр", r"реестр\w* акционер", r"собрани\w* акционер",
    r"госа\b", r"воса\b", r"сплит", r"дроблени", r"консолидац", r"допэмисс",
    r"дополнительн\w* (?:эмисс|выпуск|размещени)", r"spo\b", r"ipo\b", r"размещени\w* акци",
    r"выкуп", r"байбек", r"buyback", r"оферт", r"реорганиз", r"присоединени", r"слияни",
    r"поглощени", r"конвертац", r"делистинг", r"исключени\w* из (?:котировальн|списк)",
    r"приостановк\w* торгов", r"редомициляц", r"обмен\w* акци", r"деноминац",
    r"переименов", r"смен\w* (?:тикер|наименовани)", r"банкротств", r"дефолт",
]) + r")")

# Шаблоны «=…» — с учётом регистра (имена, совпадающие с обычными словами: «Лента»,
# «Магнит», «Полюс»), остальные — без. Такое имя без кавычек засчитывается только
# не в начале фразы: «Лента новостей…» — не компания. Текст до проверки: ё → е.
_ISSUERS: list[tuple[str, str, list[str], list[str]]] = [
    ("AFLT", "Аэрофлот", ["AFLT"], [r"аэрофлот"]),
    ("AFKS", "АФК «Система»", ["AFKS"], [r"\bафк\b", r"=«Систем\w*»"]),
    ("ALRS", "АЛРОСА", ["ALRS"], [r"алрос"]),
    ("ASTR", "Группа Астра", ["ASTR"], [r"=(?<=\S\s)Астр(?:а|ы|е|у|ой)\b", r"групп\w* «?астра"]),
    ("BANE", "Башнефть", ["BANE", "BANEP"], [r"башнефт"]),
    ("BELU", "НоваБев Групп", ["BELU"], [r"новабев", r"белуг"]),
    ("BSPB", "Банк «Санкт-Петербург»", ["BSPB"], [r"банк\w* «?санкт-петербург", r"\bбсп\b"]),
    ("CBOM", "МКБ", ["CBOM"], [r"\bмкб\b", r"московск\w* кредитн\w* банк"]),
    ("CHMF", "Северсталь", ["CHMF"], [r"северстал"]),
    ("DOMRF", "ДОМ.РФ", ["DOMRF"], [r"\bдом\.?\s?рф"]),
    ("ENPG", "ЭН+ Груп", ["ENPG"], [r"\bэн\+", r"\ben\+"]),
    ("FEES", "Россети", ["FEES"], [r"\bфск\b", r"=\bРоссет(?:и|ей|ям|ями|ях)\b(?!\s+[А-Я])"]),
    ("FESH", "ДВМП (FESCO)", ["FESH"], [r"\bдвмп\b", r"\bfesco\b", r"\bфеско\b"]),
    ("FIXR", "Fix Price", ["FIXR"], [r"fix price", r"фикс прайс"]),
    ("FLOT", "Совкомфлот", ["FLOT"], [r"совкомфлот"]),
    ("GAZP", "Газпром", ["GAZP"], [r"\bгазпром(?:а|у|ом|е)?\b(?!\s*нефт)"]),
    ("GMKN", "Норникель", ["GMKN"], [r"норникел", r"норильск\w* никел"]),
    ("HHRU", "Хэдхантер", ["HHRU"], [r"хэдхантер", r"headhunter", r"\bhh\.ru"]),
    ("HYDR", "РусГидро", ["HYDR"], [r"русгидро"]),
    ("IRAO", "Интер РАО", ["IRAO"], [r"интер рао"]),
    ("ISKJ", "Артген", ["ISKJ"], [r"артген", r"\bискч\b"]),
    ("IVAT", "IVA Technologies", ["IVAT"], [r"iva technologies", r"=\bIVA\b", r"=«ИВА»"]),
    ("KMAZ", "КАМАЗ", ["KMAZ"], [r"камаз"]),
    ("LEAS", "Европлан", ["LEAS"], [r"европлан"]),
    ("LENT", "Лента", ["LENT"], [r"=«Лент\w*»", r"=(?<=\S\s)Лент(?:а|ы|е|у|ой)\b"]),
    ("LKOH", "ЛУКОЙЛ", ["LKOH"], [r"лукойл"]),
    ("MAGN", "ММК", ["MAGN"], [r"\bммк\b", r"магнитогорск\w* металлург"]),
    ("MDMG", "МД Медикал («Мать и дитя»)", ["MDMG"], [r"мать и дитя", r"md medical", r"мд медикал"]),
    ("MGNT", "Магнит", ["MGNT"], [r"=«Магнит\w*»", r"=(?<=\S\s)Магнит(?:а|у|ом|е)?\b"]),
    ("MOEX", "Московская биржа", ["MOEX"], [r"мосбирж", r"московск\w* бирж"]),
    ("MTLR", "Мечел", ["MTLR", "MTLRP"], [r"мечел"]),
    ("MTSS", "МТС", ["MTSS", "MTSI"], [r"\bмтс\b(?![\s-]*банк)"]),
    ("MVID", "М.Видео", ["MVID"], [r"\bм\.?\s?видео"]),
    ("NLMK", "НЛМК", ["NLMK"], [r"\bнлмк\b"]),
    ("NVTK", "НОВАТЭК", ["NVTK"], [r"новатэк"]),
    ("OZON", "Ozon", ["OZON"], [r"\bozon\b", r"\bозон(?:а|у|ом|е)?\b"]),
    ("PHOR", "ФосАгро", ["PHOR"], [r"фосагро"]),
    ("PIKK", "ПИК", ["PIKK"], [r"=\bПИК(?:а|у|ом|е)?\b"]),
    ("PLZL", "Полюс", ["PLZL"], [r"=«Полюс\w*»", r"=(?<=\S\s)Полюс(?:а|у|ом|е)?\b"]),
    ("POSI", "Positive Technologies", ["POSI"], [r"positive technologies", r"=«Позитив\w*»",
                                                 r"групп\w* «?позитив"]),
    ("RAGR", "Русагро", ["RAGR"], [r"русагро"]),
    ("RASP", "Распадская", ["RASP"], [r"распадск"]),
    ("RENI", "Ренессанс Страхование", ["RENI"], [r"ренессанс страхован", r"=«Ренессанс»"]),
    ("RNFT", "РуссНефть", ["RNFT"], [r"русснефт"]),
    ("ROSN", "Роснефть", ["ROSN"], [r"роснефт"]),
    ("RTKM", "Ростелеком", ["RTKM", "RTKMP"], [r"ростелеком"]),
    ("RUAL", "РУСАЛ", ["RUAL"], [r"\bрусал"]),
    ("SBER", "Сбербанк", ["SBER", "SBERP"], [r"сбербанк", r"\bсбер(?:а|у|ом|е)?\b"]),
    ("SFIN", "ЭсЭфАй", ["SFIN"], [r"эсэфай", r"\bsfi\b"]),
    ("SGZH", "Сегежа", ["SGZH"], [r"сегеж"]),
    ("SIBN", "Газпром нефть", ["SIBN"], [r"газпром\s*нефт"]),
    ("SMLT", "ГК «Самолет»", ["SMLT"], [r"=«Самолет\w*»", r"\bгк «?самолет", r"=(?<=\S\s)Самолет(?:а|у|ом|е)?\b"]),
    ("SNGS", "Сургутнефтегаз", ["SNGS", "SNGSP"], [r"сургутнефтегаз"]),
    ("SOFL", "Софтлайн", ["SOFL"], [r"софтлайн", r"softline"]),
    ("SPBE", "СПБ Биржа", ["SPBE"], [r"\bспб бирж", r"санкт-петербургск\w* бирж"]),
    ("SVCB", "Совкомбанк", ["SVCB"], [r"совкомбанк"]),
    ("T", "Т-Технологии", ["T"], [r"т-технологи", r"\bт-банк", r"тинькофф"]),
    ("TATN", "Татнефть", ["TATN", "TATNP"], [r"татнефт"]),
    ("TRNF", "Транснефть", ["TRNFP"], [r"транснефт"]),
    ("UPRO", "Юнипро", ["UPRO"], [r"юнипро"]),
    ("VKCO", "ВК", ["VKCO"], [r"=\bВК\b", r"=\bVK\b", r"vk company"]),
    ("VTBR", "ВТБ", ["VTBR"], [r"\bвтб\b"]),
    ("WUSH", "Whoosh", ["WUSH"], [r"\bвуш\w*", r"whoosh"]),
    ("X5", "X5", ["X5"], [r"\bx5\b", r"\bикс\s?5\b"]),
    ("YDEX", "Яндекс", ["YDEX"], [r"яндекс"]),
]


@dataclass
class Issuer:
    code: str                       # RU:SBER
    name: str
    tickers: list[str]
    patterns: list[re.Pattern] = field(default_factory=list)


def _compile(pattern: str) -> re.Pattern:
    if pattern.startswith("="):
        return re.compile(pattern[1:])
    return re.compile(pattern, re.IGNORECASE)


ISSUERS: dict[str, Issuer] = {
    PREFIX + code: Issuer(PREFIX + code, name, tickers, [_compile(p) for p in patterns])
    for code, name, tickers, patterns in _ISSUERS
}
NAMES = {code: i.name for code, i in ISSUERS.items()}


def _norm(text: str) -> str:
    return (text or "").replace("ё", "е").replace("Ё", "Е")


def has_keywords(text: str) -> bool:
    return KEYWORDS.search(_norm(text).lower()) is not None


def match_issuers(text: str) -> list[str]:
    """Коды эмитентов, названных в тексте; «Газпром нефть» не даёт «Газпром»."""
    text = _norm(text)
    return [code for code, issuer in ISSUERS.items() if any(p.search(text) for p in issuer.patterns)]


def canonical_url(url: str) -> str:
    """Без UTM-меток: одна и та же статья приходит с разными параметрами рассылки."""
    return (url or "").split("?", 1)[0].split("#", 1)[0]


def _hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).lower().encode("utf-8")).hexdigest()


# ─── Кэш просмотренных ссылок ────────────────────────────────────────────────

def seen(url_hash: str) -> bool:
    with db.connect() as conn:
        return conn.execute("SELECT 1 FROM ru_seen WHERE url_hash=?", (url_hash,)).fetchone() is not None


def remember(url_hashes: list[str]) -> None:
    if not url_hashes:
        return
    with db.connect() as conn:
        conn.executemany("INSERT INTO ru_seen(url_hash) VALUES(?) ON CONFLICT(url_hash) DO NOTHING",
                         [(h,) for h in url_hashes])


def prune() -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM ru_seen WHERE seen_at < ?", (db.utc_cutoff(days=SEEN_DAYS),))


def _repeat(event: dict) -> bool:
    with db.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM events WHERE asset_code=? AND event_type=? AND COALESCE(status,'')=? "
            "AND is_test=0 AND detected_at >= ? LIMIT 1",
            (event["asset_code"], event["event_type"], event.get("status") or "",
             db.utc_cutoff(days=DEDUP_DAYS))).fetchone() is not None


# ─── Проверка ────────────────────────────────────────────────────────────────

@dataclass
class RuStats:
    fetched: int = 0
    new: int = 0
    candidates: int = 0
    llm_calls: int = 0
    cost_usd: float = 0.0
    saved: int = 0
    errors: int = 0

    def line(self) -> str:
        return (f"РФ-эмитенты: публикаций {self.fetched}, новых {self.new}, в LLM {self.candidates} "
                f"(вызовов {self.llm_calls}, ${self.cost_usd:.5f}), записано {self.saved}, ошибок {self.errors}")


async def _collect(client: httpx.AsyncClient, stats: RuStats) -> list[dict]:
    pubs: list[dict] = []
    for feed in FEEDS:
        try:
            content = await fetcher.fetch(client, feed)
            pubs += rss_monitor.parse_feed(content, feed)
        except Exception as exc:
            stats.errors += 1
            log.warning("РФ-эмитенты: лента %s недоступна: %s: %s", feed["url"], type(exc).__name__, exc)
    stats.fetched = len(pubs)
    return pubs


def select(pubs: list[dict], stats: RuStats) -> tuple[list[dict], list[str]]:
    """Бесплатные фильтры. Возвращает (кандидаты для модели, хэши отсеянных)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    candidates, dropped, batch = [], [], set()
    for p in pubs:
        h = _hash(p["url"])
        if h in batch or seen(h):
            continue
        batch.add(h)
        if p.get("published_dt") and p["published_dt"] < cutoff:
            continue
        stats.new += 1
        text = f"{p['title']} {p.get('text') or ''}"
        codes = match_issuers(text) if has_keywords(text) else []
        if not codes:
            dropped.append(h)
            continue
        candidates.append({**p, "url": canonical_url(p["url"]), "url_hash": h, "asset_codes": codes})
    return candidates, dropped


async def scan(client: httpx.AsyncClient, provider) -> RuStats:
    """Одна проверка. Исключений не бросает: сбой не должен мешать основному конвейеру."""
    from app.monitor import _normalize_event, _target_asset, classification_ok

    stats = RuStats()
    try:
        candidates, dropped = select(await _collect(client, stats), stats)
        remember(dropped)
        stats.candidates = len(candidates)
        if candidates:
            items = [{"index": i, "title": p["title"], "published_at": p.get("published_at"),
                      "source": p.get("source"), "url": p["url"], "text": p.get("text", ""),
                      "asset": "; ".join(f"{c} — {NAMES[c]}" for c in p["asset_codes"])}
                     for i, p in enumerate(candidates)]
            classifications, usage, failed = await classify_publications(provider, items)
            _record(provider, usage, stats)
            done = []
            for i, pub in enumerate(candidates):
                if i in failed:
                    continue          # вернётся в следующую проверку
                done.append(pub["url_hash"])
                c = classifications.get(i)
                if not c:
                    continue
                ok, _ = classification_ok(c)
                target = _target_asset(c, pub["asset_codes"])
                if not ok or not target or credit.is_rating(c.get("event_type")):
                    continue
                event = _normalize_event(target, {**c, "title": pub["title"],
                                                  "sources": [{"name": pub.get("source"), "url": pub["url"]}]})
                if db.event_exists(event["fingerprint"]) or _repeat(event):
                    continue
                if db.save_event(event):
                    db.mark_sent(event["fingerprint"])
                    stats.saved += 1
            remember(done)
        prune()
    except Exception:
        stats.errors += 1
        log.exception("РФ-эмитенты: проверка не удалась")
    log.info("%s", stats.line())
    return stats


def _record(provider, usage: LLMUsage, stats: RuStats) -> None:
    stats.llm_calls = usage.calls
    stats.cost_usd = usage.cost_usd
    if usage.calls:
        db.record_llm_usage(provider.name, provider.model, usage.calls, usage.input_tokens,
                            usage.output_tokens, usage.cost_usd, 0)


def tickers_for(asset_code: str) -> list[str]:
    issuer = ISSUERS.get(asset_code)
    return issuer.tickers if issuer else []
