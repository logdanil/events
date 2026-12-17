"""Единый LLM-слой: все обращения к модели идут только через LLMProvider.

Модель выполняет ТОЛЬКО классификацию публикаций (JSON in → JSON out).
Оформление сообщений — исключительно локально, в app/formatters.py.
Провайдер по умолчанию — Google Gemini 2.5 Flash через REST (без тяжёлых SDK).
"""
from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from app import credit
from app.config import settings
from app.fetcher import plain_text
from app.retry import with_retries

log = logging.getLogger(__name__)

# Канонические типы событий для классификатора.
EVENT_TYPES = [
    "stock_split", "reverse_split", "dividend", "special_dividend", "delisting",
    "trading_suspension", "merger", "acquisition", "spin_off", "adr_ratio_change",
    "symbol_change", "isin_change", "etf_liquidation", "methodology_change",
    "index_rebalance", "contract_specification_change", "margin_change", "exchange_policy_change",
    "bankruptcy",
    "tender_offer", "rights_issue", "share_issuance", "capital_return",
    "listing", "conversion", "name_change",
    "network_upgrade", "network_outage", "halving", "token_burn",
    *credit.NEW_CREDIT_TYPES, "other",
]

# Цены USD за 1M токенов (input, output). Обновляются здесь при смене тарифов.
# Для gemini-3.5-flash взяты тарифы flash-класса — сверьте с актуальным прайсом Google.
MODEL_PRICES = {
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.0-flash": (0.10, 0.40),
}

MAX_TEXT_CHARS = 1200  # описание из ленты; полный текст — только у площадок (content.CONTENT_TEXT_LIMIT)

# Адрес Google News — непрозрачный base64-редирект без информации для модели
# (~100 токенов на публикацию); издание уже указано в заголовке и в source.
_OPAQUE_URL_HOSTS = ("news.google.com",)
_WORDS_RE = re.compile(r"\w+", re.UNICODE)


def prompt_item(it: dict) -> dict:
    """Публикация для промпта: без HTML, без дубля заголовка в тексте
    (описание Google News = заголовок + издание) и без непрозрачных адресов."""
    title = (it.get("title") or "")[:300]
    # Текст первоисточника площадки (app/content.py) — длиннее обычного описания ленты.
    text = plain_text(it.get("text"))[:it.get("text_limit") or MAX_TEXT_CHARS]
    if text and set(_WORDS_RE.findall(text.lower())) <= set(_WORDS_RE.findall(title.lower())):
        text = ""
    url = it.get("url") or ""
    item = {"index": it["index"], "asset": it.get("asset"), "title": title,
            "date": it.get("published_at"), "source": it.get("source")}
    if url and urlsplit(url).hostname not in _OPAQUE_URL_HOSTS:
        item["url"] = url
    if text:
        item["text"] = text
    return item

PROMPT_HEADER = """Классифицируй публикации о корпоративных событиях. Только классификация, никакого оформления.
У каждой публикации указано поле "asset" — один или несколько активов-кандидатов ("КОД — название; КОД — название").
Верни СТРОГО JSON-массив (без markdown и пояснений) с объектом для КАЖДОЙ входной публикации:
{"index": <номер из входа>, "asset_code": "<КОД кандидата, о котором публикация, или null>", "about_asset": true|false, "is_event": true|false, "event_type": "<из списка ниже>",
 "severity": "critical|high|medium|low", "confidence": 0..1,
 "summary": "суть по-русски, 1-3 предложения, только факты (у площадки — до 5, со всеми датами)",
 "impact": "возможное влияние на цену/количество бумаг/параметры контракта, 1-2 предложения или null",
 "event_date": "YYYY-MM-DD"|null, "publication_date": "YYYY-MM-DD"|null, "effective_date": "YYYY-MM-DD"|null,
 "status": "confirmed|reported|preliminary|rumor", "action_required": true|false,
 "rating_agency": "S&P|Moody's|Fitch|null",
 "key_parameters": [{"label": "...", "value": "..."}]}

asset_code — ровно один КОД из поля "asset": актив, о котором публикация. Новость о компании
относится к самой компании, а не к фонду/индексу, в состав которого она входит (эмиссия Alibaba —
это ALIBABA, а не Tracker Fund; новость о Novartis не относится к DAX). Если ни один кандидат
не подходит — asset_code=null, about_asset=false, is_event=false.
about_asset — публикация именно о компании/фонде/контракте с этим кодом (его эмитенте),
а не о другой компании, которая лишь упомянута рядом или входит в состав фонда. Если нет — about_asset=false и is_event=false.
publication_date — дата публикации статьи из её текста/даты (обязательно, если она есть в данных): устаревшие статьи отсеиваются по ней.
is_event=true ТОЛЬКО для первичного сообщения о самом корпоративном действии
(официальное объявление, уведомление биржи/регулятора, новость о факте). Планы, ожидания,
«приближается к…», «может…» из аналитических статей без официального объявления — is_event=false.

Криптоактивы (индексы МосБиржи на BTC/ETH/SOL/XRP/TRX/BNB): событие — хардфорк/обновление протокола
с датой активации (network_upgrade), остановка или перезапуск сети (network_outage), халвинг (halving),
делистинг монеты с крупной биржи (delisting), сжигание токенов (token_burn), изменение методики индекса.
Динамика цены, листинг новых торговых пар, партнёрства, маркетинговые акции бирж — НЕ событие.
Товарные контракты (LME/CME/ICE/LBMA — металлы, нефть, газ, софты): событие — изменение
гарантийного обеспечения/маржинальных требований биржей (margin_change), изменение спецификации,
лота, шага цены, месяцев поставки или метода расчёта (contract_specification_change), делистинг
контракта, приостановка торгов, изменение методологии ценового эталона (methodology_change).
Движение цены, запасы, прогнозы спроса и предложения — НЕ событие.
Биржевые площадки (тип VENUE, например CME — CME Group: CME, CBOT, NYMEX, COMEX): кандидат-площадка
означает, что публикация пришла из официальной ленты биржи и не называет конкретный наш контракт;
в названии площадки перечислены наши инструменты, рассчитываемые по её ценам (нефть WTI, газ Henry Hub,
золото, серебро, платина, палладий, кукуруза, соя). Событие (exchange_policy_change) — изменение,
которое влияет на исполнение и расчёты по ЭТИМ инструментам, то есть действует либо на все контракты
площадки, либо на их классы (энергоносители, металлы, сельхозтовары):
политика рыночных данных и доступа к ценам (задержка или частота котировок, перенос расчётных цен,
фиксингов, final settlements за регистрацию/платный доступ, время и формат публикации расчётных цен
и Daily Bulletin), время и порядок расчёта цен, торговые часы и праздничный график, биржевые
и клиринговые сборы, правила биржи (rulebook), ценовые лимиты и ограничители, изменения маржи
(performance bond) для энергоносителей, металлов или сельхозтоваров.
В key_parameters — «Что меняется», «Кого касается», «Дата вступления»; effective_date — дата вступления в силу.
У публикаций площадки "text" — текст первоисточника (статья, PDF уведомления): решение принимай по нему,
а не по заголовку. В summary перечисли конкретные изменения с датами (что, с какого числа, для кого:
например, расчётные цены доступны только на следующий день, фиксинги — после регистрации), в impact —
чем это грозит расчётам по нашим инструментам; в key_parameters — по пункту на каждое изменение
(«С 12.12.2026»: «…», «С 01.01.2027»: «…»). Если изменения касаются только чужих классов — is_event=false.
НЕ событие: изменения, ограниченные классами, которых среди наших нет, — процентные ставки, валюты
и их расчётные цены, фондовые индексы, отдельные акции (single stock futures), криптовалюты,
электроэнергия, спортивные индексы, удобрения, квоты на выбросы; запуск и изменение отдельных
чужих контрактов и опционов; требования к клиринговым членам по чужим классам; объёмы и рекорды
торгов, аналитика, обучающие статьи, вебинары, технические уведомления для разработчиков API;
новости CME Group Inc. как компании (отчётность, дивиденды, сделки).
Российские эмитенты (коды RU:…): событие — то, что меняет цену акции или условия фьючерса:
дивиденды (dividend): рекомендация совета директоров (status=preliminary), решение собрания акционеров
(confirmed), отказ от выплаты; в key_parameters — «Размер на акцию», «Период», «Дата закрытия реестра»,
дата закрытия реестра — effective_date; сплит/консолидация (stock_split/reverse_split), допэмиссия и SPO
(share_issuance), обратный выкуп акций (capital_return), оферта и принудительный выкуп (tender_offer),
реорганизация, присоединение, слияние (merger), конвертация привилегированных акций (conversion),
делистинг и приостановка торгов, редомициляция (conversion). Прогнозы дивидендов аналитиками,
«основные события дня», календари и обзоры — НЕ событие; RU:-коды не используют rating_agency.
Кредитный риск эмитента (только акции и депозитарные расписки; не фонды, индексы, товары, криптоактивы):
- рейтинговое действие S&P Global Ratings, Moody's Ratings или Fitch Ratings по самому эмитенту
  или его долговым обязательствам: понижение, в том числе до уровня дефолта (credit_rating_downgrade),
  повышение (credit_rating_upgrade), изменение прогноза без изменения рейтинга (credit_outlook_change),
  постановка на пересмотр или снятие с него — CreditWatch, Rating Watch, review (credit_watch),
  присвоение впервые (credit_rating_assigned), отзыв (credit_rating_withdrawn).
  rating_agency — агентство из списка, иначе null. В key_parameters укажи, если есть в тексте:
  «Агентство», «Объект рейтинга» (эмитент или выпуск), «Рейтинг: было», «Рейтинг: стало»,
  «Прогноз: было», «Прогноз: стало», «Пересмотр» (направление).
  Подтверждение рейтинга без изменения рейтинга, прогноза или статуса пересмотра — НЕ событие.
  Рекомендации аналитиков по акциям (upgrade/downgrade, «покупать», целевая цена), ESG-оценки,
  рейтинги других агентств, суверенные рейтинги стран, рейтинги самих агентств как компаний — НЕ события.
- банкротство и несостоятельность: заявление, начало процедуры, Chapter 11/7/15, внешнее управление (bankruptcy);
  дефолт: пропуск купона, погашения или иного платежа по долгу, в том числе после льготного периода (payment_default);
  реструктуризация или вынужденный обмен долга из-за финансовых трудностей, мораторий,
  соглашение с кредиторами (debt_restructuring); обычное рефинансирование и новый выпуск долга — НЕ событие;
  нарушение ковенант, требование или событие досрочного погашения (covenant_breach);
  официальное предупреждение компании или аудитора о сомнениях в непрерывности деятельности (going_concern_warning).
  Сокращения персонала и реорганизация бизнеса без изменения долга — НЕ debt_restructuring.
is_event=false обязательно, если:
- публикация НЕ о самом активе из поля "asset" (не о его эмитенте, фонде или контракте) —
  событие у другой компании не относится к этому активу, даже если оно значимое;
- это пересказ, обсуждение, интервью, мнение, комментарий аналитиков или последствия
  УЖЕ объявленного события («аналитики считают…», «эксперт обсуждает…», «на фоне листинга…»,
  «после дебюта…», реакция рынка на событие) — само событие уже было объявлено ранее;
- изменение долей инвесторов/фондов в бумаге (13F, "stake boosted/increased/trimmed", позиции управляющих);
- движение цены, аналитика, прогнозы, рекомендации, обзор рынка, обычная квартальная отчётность;
- для ETF: новости об отдельных компаниях из состава фонда или об индексе — не события самого ETF.
Формат ответа на решение не влияет: сначала реши about_asset и is_event по правилам выше.
Полный объект — при is_event=true. При is_event=false (в том числе при about_asset=false)
верни короткий объект без остальных полей:
{"index": <номер>, "asset_code": "<КОД или null>", "about_asset": true|false, "is_event": false,
 "event_type": "<из списка ниже>", "summary": "суть по-русски, одно короткое предложение"}
Допустимые event_type: """ + ", ".join(EVENT_TYPES) + "\nПубликации:\n"


@dataclass
class LLMUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "LLMUsage") -> None:
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cost_usd += other.cost_usd


def _parse_json_array(text: str) -> list[dict]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        log.warning("LLM вернула невалидный JSON: %.500s", text)
        return []
    return [x for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []


class LLMProvider(ABC):
    """Интерфейс LLM: чтобы заменить модель, достаточно нового провайдера."""
    name: str = "abstract"
    model: str = ""

    @abstractmethod
    async def classify_batch(self, items: list[dict]) -> tuple[list[dict], LLMUsage]:
        """Один вызов модели для батча публикаций. Каждый item:
        {"index", "title", "published_at", "source", "url", "text"}.
        Возвращает (список классификаций c полем index, использование)."""

    async def generate(self, prompt: str, max_output_tokens: int = 1024) -> tuple[str, LLMUsage]:
        """Свободная генерация текста (используется только для ежедневного саммари)."""
        raise NotImplementedError


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self.api_key = api_key or settings.google_api_key
        self.model = model or settings.model
        self._client = httpx.AsyncClient(timeout=60)

    def _cost(self, input_tokens: int, output_tokens: int) -> float:
        price_in, price_out = MODEL_PRICES.get(self.model, MODEL_PRICES["gemini-2.5-flash"])
        return input_tokens / 1e6 * price_in + output_tokens / 1e6 * price_out

    def _build_prompt(self, items: list[dict]) -> str:
        return PROMPT_HEADER + "\n".join(
            json.dumps(prompt_item(it), ensure_ascii=False) for it in items)

    async def classify_batch(self, items: list[dict]) -> tuple[list[dict], LLMUsage]:
        if not items:
            return [], LLMUsage()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        payload = {
            "contents": [{"role": "user", "parts": [{"text": self._build_prompt(items)}]}],
            # thinkingBudget=0: для классификации размышления не нужны,
            # а thinking-токены тарифицируются как выходные (сокращает стоимость в разы).
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0,
                                 "thinkingConfig": {"thinkingBudget": 0}},
        }

        async def call():
            response = await self._client.post(url, json=payload,
                                               headers={"x-goog-api-key": self.api_key})
            response.raise_for_status()
            return response.json()

        data = await with_retries(call, what=f"Gemini classify ({len(items)} публикаций)")
        text = "".join(
            part.get("text", "")
            for cand in data.get("candidates", [])[:1]
            for part in cand.get("content", {}).get("parts", []))
        meta = data.get("usageMetadata", {})
        input_tokens = int(meta.get("promptTokenCount", 0))
        # thoughtsTokenCount тарифицируется как выходные токены.
        output_tokens = int(meta.get("candidatesTokenCount", 0)) + int(meta.get("thoughtsTokenCount", 0))
        usage = LLMUsage(calls=1, input_tokens=input_tokens, output_tokens=output_tokens,
                         cost_usd=self._cost(input_tokens, output_tokens))
        results = _parse_json_array(text)
        log.info("Gemini: %d публикаций → %d классификаций, %d+%d токенов, $%.5f",
                 len(items), len(results), input_tokens, output_tokens, usage.cost_usd)
        return results, usage

    async def generate(self, prompt: str, max_output_tokens: int = 1024) -> tuple[str, LLMUsage]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": max_output_tokens,
                                 "thinkingConfig": {"thinkingBudget": 0}},
        }

        async def call():
            response = await self._client.post(url, json=payload,
                                               headers={"x-goog-api-key": self.api_key})
            response.raise_for_status()
            return response.json()

        data = await with_retries(call, what="Gemini generate")
        text = "".join(
            part.get("text", "")
            for cand in data.get("candidates", [])[:1]
            for part in cand.get("content", {}).get("parts", []))
        meta = data.get("usageMetadata", {})
        input_tokens = int(meta.get("promptTokenCount", 0))
        output_tokens = int(meta.get("candidatesTokenCount", 0)) + int(meta.get("thoughtsTokenCount", 0))
        usage = LLMUsage(calls=1, input_tokens=input_tokens, output_tokens=output_tokens,
                         cost_usd=self._cost(input_tokens, output_tokens))
        return text.strip(), usage

    async def aclose(self) -> None:
        await self._client.aclose()


def get_provider() -> LLMProvider:
    if settings.llm_provider.lower() == "gemini":
        return GeminiProvider()
    raise ValueError(f"Неизвестный LLM_PROVIDER: {settings.llm_provider}")


async def classify_publications(provider: LLMProvider, items: list[dict],
                                batch_size: int | None = None
                                ) -> tuple[dict[int, dict], LLMUsage, set[int]]:
    """Пакетная классификация: N публикаций → ceil(N/batch_size) вызовов модели.
    Возвращает (index → классификация, использование, индексы сбойных батчей).
    Публикации из сбойных батчей НЕ должны помечаться обработанными —
    они обязаны попасть в следующий скан."""
    batch_size = batch_size or settings.llm_batch_size
    total = LLMUsage()
    by_index: dict[int, dict] = {}
    failed: set[int] = set()
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        try:
            results, usage = await provider.classify_batch(batch)
        except Exception:
            log.exception("Классификация батча (%d публикаций) не удалась", len(batch))
            failed.update(int(it["index"]) for it in batch)
            continue
        total.add(usage)
        for r in results:
            try:
                by_index[int(r.get("index"))] = r
            except (TypeError, ValueError):
                continue
    return by_index, total, failed
