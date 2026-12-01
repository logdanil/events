"""Мониторинг кредитного риска эмитентов: кредитные события и рейтинговые действия.

Работает внутри общего конвейера (источники → фильтры → Gemini → база → рассылка):
здесь только перечень типов, их подписи и правила, общие для монитора,
форматирования и ежедневной кредитной сводки. Модуль не обращается к базе.
"""
from __future__ import annotations

import re

# Рейтинговые действия ведущих агентств (S&P Global Ratings, Moody's Ratings, Fitch Ratings).
RATING_EVENT_TYPES = (
    "credit_rating_downgrade",   # понижение рейтинга, в том числе до уровня дефолта
    "credit_rating_upgrade",     # повышение рейтинга
    "credit_outlook_change",     # изменение прогноза без изменения рейтинга
    "credit_watch",              # постановка на пересмотр / снятие с пересмотра
    "credit_rating_assigned",    # присвоение рейтинга впервые
    "credit_rating_withdrawn",   # отзыв рейтинга
)

# Кредитные события эмитента. bankruptcy — общий тип с корпоративными событиями.
CREDIT_EVENT_TYPES = (
    "bankruptcy",
    "payment_default",           # пропуск купона, погашения или иного платежа по долгу
    "debt_restructuring",        # реструктуризация/обмен долга из-за трудностей, мораторий
    "covenant_breach",           # нарушение ковенант, требование досрочного погашения
    "going_concern_warning",     # сомнения в непрерывности деятельности
)

CREDIT_TYPES = RATING_EVENT_TYPES + CREDIT_EVENT_TYPES
# Новые типы (все, кроме банкротства) — только для эмитентов акций и депозитарных
# расписок: у фондов, индексов, товаров и криптоактивов нет кредитного профиля эмитента.
NEW_CREDIT_TYPES = tuple(t for t in CREDIT_TYPES if t != "bankruptcy")
CREDIT_INSTRUMENT_TYPES = ("SHARE", "ADR")

TYPE_RU = {
    "credit_rating_downgrade": "Понижение кредитного рейтинга",
    "credit_rating_upgrade": "Повышение кредитного рейтинга",
    "credit_outlook_change": "Изменение прогноза по кредитному рейтингу",
    "credit_watch": "Пересмотр кредитного рейтинга",
    "credit_rating_assigned": "Присвоение кредитного рейтинга",
    "credit_rating_withdrawn": "Отзыв кредитного рейтинга",
    "payment_default": "Дефолт по долговым обязательствам",
    "debt_restructuring": "Реструктуризация долга",
    "covenant_breach": "Нарушение условий долга",
    "going_concern_warning": "Сомнения в непрерывности деятельности",
}

# Важность по типу, если модель её не вернула. Проверяется раньше общих правил
# formatters: там «upgrade» означает обновление сети и дало бы «высокую» повышению рейтинга.
SEVERITY = {
    "payment_default": "CRITICAL",
    "debt_restructuring": "CRITICAL",
    "credit_rating_downgrade": "HIGH",
    "covenant_breach": "HIGH",
    "going_concern_warning": "HIGH",
    "credit_watch": "HIGH",
    "credit_rating_withdrawn": "MEDIUM",
    "credit_outlook_change": "MEDIUM",
    "credit_rating_upgrade": "MEDIUM",
    "credit_rating_assigned": "LOW",
}

AGENCIES = ("S&P", "Moody's", "Fitch")
_AGENCY_PATTERNS = (
    ("S&P", re.compile(r"s\s*&\s*p|standard\s*(?:&|and)\s*poor", re.I)),
    ("Moody's", re.compile(r"moody", re.I)),
    ("Fitch", re.compile(r"fitch", re.I)),
)

# Ленты рейтинговых действий агентств (сид в db._DEFAULT_GLOBAL_SOURCES): по этой
# метке в имени источника matcher узнаёт публикацию агентства.
AGENCY_FEED_MARK = "рейтинговые действия (индекс Google News)"

# Повтор: событие того же типа по тому же эмитенту за окно. Для рейтингов учитывается
# агентство (действие второго агентства — отдельное событие). Окно короче общих
# 14 дней: следующий этап (новая просрочка, ещё одно понижение) не должен теряться.
DEDUP_DAYS = 7


def is_credit(event_type: str | None) -> bool:
    return (event_type or "").strip().lower() in CREDIT_TYPES


def is_rating(event_type: str | None) -> bool:
    return (event_type or "").strip().lower() in RATING_EVENT_TYPES


def normalize_agency(value) -> str | None:
    """«S&P Global Ratings», «Moody's Investors Service», «Fitch» → S&P / Moody's / Fitch.
    Прочие агентства и пустые значения → None."""
    if not value:
        return None
    text = str(value)
    for name, pattern in _AGENCY_PATTERNS:
        if pattern.search(text):
            return name
    return None


def rejection_reason(event_type: str | None, instrument_type: str | None,
                     agency: str | None) -> str:
    """Почему кредитное событие не подходит («» — подходит). Некредитные типы не проверяются."""
    t = (event_type or "").strip().lower()
    if t in NEW_CREDIT_TYPES and (instrument_type or "").upper() not in CREDIT_INSTRUMENT_TYPES:
        return f"кредитное событие не для эмитента акций/расписок ({instrument_type or '—'})"
    if t in RATING_EVENT_TYPES and agency not in AGENCIES:
        return "рейтинговое действие не S&P, Moody's или Fitch"
    return ""
