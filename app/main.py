from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dt_time
from pathlib import Path

from telegram import InputFile, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from app import credit, dashboard, db, emailer, formatters, health, llm, matcher
from app.bot import (
    start, show_id, list_assets, add_asset, add_source, remove_asset,
    set_interval, pause, resume, digest, status, setup_commands,
    dbstats, test_event, test_report, add_alias_cmd, find_assets, resolve_or_reply,
    events_history, show_event, reply_html, send_html_message, cost,
    match_test, unmatched_cmd, match_cmd, ignore_publication, set_id_cmd, rematch,
    queue_cmd, delete_test, delete_event_cmd, add_user, remove_user, users,
    reports_cmd, scans_history, articles,
    add_email, remove_email, emails, test_email_cmd, export_recipients, import_users,
    sources_cmd, disable_source,
)
from app.config import redact, settings
from app.formatters import MSK
from app.monitor import MIN_CONFIDENCE, Monitor, ScanStats, classification_ok, _normalize_event
from app.retry import with_retries

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class _RedactingFormatter(logging.Formatter):
    """Маскирует секреты во всём выводе лога, включая traceback и тексты исключений
    (URL запросов, ответы API)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


for _handler in logging.getLogger().handlers:
    _handler.setFormatter(_RedactingFormatter(_handler.formatter._fmt if _handler.formatter else None))
# httpx пишет каждый запрос (getUpdates раз в 10 с) вместе с токеном бота в URL —
# шум в логах и утечка секрета; оставляем только предупреждения.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

monitor = Monitor()
scan_lock = asyncio.Lock()

async def send_events(app: Application, events: list[dict]) -> None:
    # Events saved earlier but never delivered (e.g. Telegram was down) are retried first.
    pending = {e["fingerprint"]: e for e in db.unsent_events()}
    for e in events:
        pending.setdefault(e["fingerprint"], e)
    subscriber_ids = [s["chat_id"] for s in db.list_subscribers()]
    for event in pending.values():
        asset = db.get_asset(event["asset_code"])
        text = formatters.format_event_short(event, asset)
        markup = formatters.event_details_button(event["id"]) if event.get("id") else None
        try:
            await with_retries(
                lambda text=text, markup=markup: send_html_message(
                    app.bot, settings.admin_telegram_id, text, reply_markup=markup),
                what=f"Telegram send [{event['asset_code']}]",
            )
        except Exception as exc:
            log.exception("Failed to deliver event %s, will retry on next scan", event["fingerprint"])
            a = health.check_delivery("telegram", str(settings.admin_telegram_id), exc)
            if a: health.pending_alerts.append(a)
            continue
        health.check_delivery("telegram", str(settings.admin_telegram_id), None)
        # sent_at ставится по доставке администратору; сбой у отдельного подписчика
        # (заблокировал бота и т.п.) не должен вызывать повторную рассылку всем.
        db.mark_sent(event["fingerprint"])
        # Дублирование на почту: полный отчёт о событии (best-effort, не блокирует TG).
        await emailer.send_email(emailer.event_subject(event),
                                 formatters.format_event_full(event, asset))
        for chat_id in subscriber_ids:
            try:
                await with_retries(
                    lambda text=text, markup=markup, chat_id=chat_id: send_html_message(
                        app.bot, chat_id, text, reply_markup=markup),
                    what=f"Telegram send subscriber {chat_id}",
                )
            except Exception as exc:
                log.warning("Не удалось доставить событие подписчику %s", chat_id)
                a = health.check_delivery("telegram", str(chat_id), exc)
                if a: health.pending_alerts.append(a)
            else:
                health.check_delivery("telegram", str(chat_id), None)


async def event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «Подробнее» под кратким уведомлением: присылает полный отчёт.
    Доступна администратору и подписчикам уведомлений."""
    from app.bot import is_viewer
    query = update.callback_query
    if not is_viewer(update):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    event_id = int(query.data.split(":", 1)[1])
    e = db.get_event(event_id)
    if not e:
        await query.message.reply_text(f"Событие #{event_id} не найдено.")
        return
    await reply_html(query.message, formatters.format_event_full(e, db.get_asset(e["asset_code"])))


async def notify_health(bot, extra_alerts: list[dict] | None = None) -> None:
    """Отправляет администратору накопленные алерты здоровья и сообщения о
    восстановлении. Дедупликация и cooldown — внутри health.report()."""
    alerts, resolved = health.drain()
    alerts += extra_alerts or []
    if not settings.admin_telegram_id:
        return
    for a in alerts:
        try:
            # Запись без severity — «восстановлено», случайно попавшее в очередь тревог.
            text = health.format_alert(a) if a.get("severity") else health.format_resolved(a)
            await send_html_message(bot, settings.admin_telegram_id, text,
                                    silent=(a.get("severity", "info") == "info"))
        except Exception:
            log.exception("Не удалось отправить health-алерт")
    for r in resolved:
        try:
            await send_html_message(bot, settings.admin_telegram_id, health.format_resolved(r), silent=True)
        except Exception:
            log.exception("Не удалось отправить сообщение о восстановлении")


async def _pin_report(bot, chat_id: int, message_id: int) -> None:
    """Закрепляет отчёт с событиями; предыдущий закреп бота снимается,
    чтобы наверху чата всегда висело самое свежее «внимание, события»."""
    key = f"pinned_report_{chat_id}"
    previous = db.get_setting(key, "")
    if previous:
        try:
            await bot.unpin_chat_message(chat_id=chat_id, message_id=int(previous))
        except Exception:
            pass  # старый закреп мог быть снят вручную — не мешаем
    try:
        await bot.pin_chat_message(chat_id=chat_id, message_id=message_id,
                                   disable_notification=True)
        db.set_setting(key, str(message_id))
    except Exception:
        log.warning("Не удалось закрепить сообщение в чате %s", chat_id)


async def scheduled_scan(context: ContextTypes.DEFAULT_TYPE) -> None:
    if scan_lock.locked():
        log.warning("Scan skipped: previous scan is still running")
        return
    async with scan_lock:
        stats = ScanStats()
        started_at = datetime.now(MSK)
        try:
            # По расписанию опрашиваются только источники с истёкшим refresh_interval.
            events = await monitor.scan_all(due_only=True, stats=stats)
        except Exception as exc:
            log.exception("Scheduled scan failed")
            a = health.report("pipeline", "scan_crashed",
                              f"Плановая проверка упала с ошибкой {type(exc).__name__}: {str(exc)[:200]}",
                              severity="critical")
            await notify_health(context.application.bot, [a] if a else None)
            return
        health.resolve("pipeline", "scan_crashed")
        await send_events(context.application, events)
        await dashboard.push()
        await notify_health(context.application.bot, health.check_scan_totals(stats))
    # Отчёт о проверке: события отправляются всегда; сводку без новых событий получают
    # только те, у кого отчёты о проверках включены (личная настройка /reports).
    from app.bot import scan_report_recipients
    recipients = scan_report_recipients(has_events=bool(events))
    if recipients:
        summary = formatters.format_scan_summary(stats, started_at=started_at,
                                                 finished_at=datetime.now(MSK), new_events=events)
        for chat_id in recipients:
            try:
                # Отчёт без новых событий приходит без звука; со звуком — только события.
                message = await send_html_message(context.application.bot, chat_id, summary,
                                                  silent=not events)
                if events and message is not None:
                    await _pin_report(context.application.bot, chat_id, message.message_id)
            except Exception:
                log.warning("Не удалось отправить отчёт о проверке получателю %s", chat_id)


async def _run_manual_scan(update: Update, context: ContextTypes.DEFAULT_TYPE,
                           force_full: bool) -> None:
    from app.bot import guard
    if not await guard(update):
        return
    if scan_lock.locked():
        await update.effective_message.reply_text("Проверка уже выполняется.")
        return
    label = "полную проверку (с резервным поиском)" if force_full else "проверку"
    progress_message = await update.effective_message.reply_text(f"Запускаю {label}…")

    async def progress(done: int, total: int, step: str):
        try:
            await progress_message.edit_text(f"Шаг {done}/{total}: {step}")
        except Exception:
            pass

    async with scan_lock:
        stats = ScanStats()
        started_at = datetime.now(MSK)
        try:
            events = await monitor.scan_all(progress=progress, stats=stats, force_full=force_full)
        except Exception as exc:
            log.exception("Manual scan failed")
            await progress_message.edit_text(
                f"Проверка завершилась ошибкой: {type(exc).__name__}: {str(exc)[:200]}")
            a = health.report("pipeline", "scan_crashed",
                              f"Ручная проверка упала: {type(exc).__name__}: {str(exc)[:200]}",
                              severity="critical")
            await notify_health(context.application.bot, [a] if a else None)
            return
        health.resolve("pipeline", "scan_crashed")
        await send_events(context.application, events)
        await dashboard.push()
        await notify_health(context.application.bot, health.check_scan_totals(stats))
    summary = formatters.format_scan_summary(stats, started_at=started_at,
                                             finished_at=datetime.now(MSK), new_events=events)
    try:
        await progress_message.edit_text(summary, parse_mode="HTML")
    except Exception:
        await progress_message.edit_text(formatters.strip_html(summary))
    if events:
        await _pin_report(context.application.bot, progress_message.chat_id,
                          progress_message.message_id)
    # Сводку ручной проверки получают и остальные (кроме чата, где команда запущена):
    # с новыми событиями — все, без событий — у кого включены отчёты (/reports).
    from app.bot import scan_report_recipients
    invoker = update.effective_user.id if update.effective_user else None
    for chat_id in scan_report_recipients(has_events=bool(events)):
        if chat_id == invoker:
            continue
        try:
            message = await send_html_message(context.application.bot, chat_id, summary,
                                              silent=not events)
            if events and message is not None:
                await _pin_report(context.application.bot, chat_id, message.message_id)
        except Exception:
            log.warning("Не удалось отправить сводку проверки получателю %s", chat_id)


async def manual_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_manual_scan(update, context, force_full=False)


async def full_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_manual_scan(update, context, force_full=True)


async def process_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/processqueue — обработать очередь pending_llm через Gemini: без сетевого
    поиска, только сохранённые публикации → классификация → события."""
    from app.bot import guard
    if not await guard(update):
        return
    rows = db.pending_matched_publications()
    if not rows:
        await update.effective_message.reply_text("Очередь pending_llm пуста.")
        return
    if scan_lock.locked():
        await update.effective_message.reply_text("Проверка уже выполняется, попробуйте позже.")
        return
    progress_message = await update.effective_message.reply_text(
        f"Обрабатываю очередь: {len(rows)} публикаций…")
    async with scan_lock:
        stats = ScanStats()
        filtered = [{
            "url": row["url"], "url_hash": row["url_hash"], "title_hash": row["title_hash"],
            "title": row["title"] or "", "text": row["text"] or "",
            "published_at": row["published_at"], "source": row["source"],
            "asset_codes": [row["best_asset"]] if row["best_asset"] else [],
        } for row in rows if row["best_asset"]]
        stats.after_filter = len(filtered)
        events = await monitor.classify(filtered, stats)
        new_events = monitor.save_events(events, stats)
        await send_events(context.application, new_events)
        await dashboard.push()
        if stats.llm_calls:
            db.record_llm_usage(monitor.llm.name, monitor.llm.model, stats.llm_calls,
                                stats.tokens_in, stats.tokens_out, stats.cost_usd, 0)
    text = (f"Очередь обработана: {len(filtered)} публикаций\n"
            f"• вызовов Gemini: {stats.llm_calls}\n"
            f"• событий от модели: {stats.llm_events}\n"
            f"• новых событий: {stats.saved}\n"
            f"• дубликатов: {stats.duplicates}\n"
            f"• отклонено: {stats.rejected}\n"
            + (f"• сбой LLM: {stats.llm_failed} останутся в очереди\n" if stats.llm_failed else "")
            + f"• стоимость: ${stats.cost_usd:.5f}")
    await progress_message.edit_text(text)


async def pipe_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/pipetest АКТИВ [mock] — сквозной локальный тест конвейера на демо-публикации.
    Создаёт тестовое событие (is_test=1), не попадающее в рабочие списки."""
    from app.bot import guard
    from app.monitor import classification_ok, _normalize_event
    if not await guard(update):
        return
    msg = update.effective_message
    args = list(context.args)
    mock = bool(args) and args[-1].lower() == "mock"
    if mock:
        args.pop()
    if not args:
        await msg.reply_text("Формат: /pipetest АКТИВ [mock]")
        return
    asset = await resolve_or_reply(update, " ".join(args))
    if not asset:
        return
    stages: list[str] = [f"🧪 Сквозной тест конвейера для {asset['code']}"
                         + (" (mock, без Gemini)" if mock else "")]
    title = f"{asset['name'].split(' (')[0]} declares quarterly distribution"
    pub = {"url": f"https://pipetest.local/{asset['code']}/{int(datetime.now().timestamp())}",
           "title": title, "text": "", "published_at": str(datetime.now(MSK).date()),
           "source": "pipetest", "subscribers": [asset["code"]], "source_id": -1}
    stages.append(f"1. Публикация: «{title}»")

    keywords_ok = matcher.has_corporate_keywords(pub)
    stages.append(f"2. Keyword-фильтр: {'пройден' if keywords_ok else 'НЕ пройден'}")
    if not keywords_ok:
        await _say(msg, "\n".join(stages))
        return

    profiles = matcher.build_profiles(db.list_assets(enabled_only=True), db.list_matcher_rules())
    profile = next(p for p in profiles if p.code == asset["code"])
    result = matcher.match_one(pub, profile)
    stages.append(f"3. Matcher: score {result.score:.2f} [{result.confidence}] — "
                  f"{', '.join(result.matched_by) or 'нет признаков'}")
    if result.confidence not in ("high", "medium"):
        stages.append("Публикация не достигла high/medium — в Gemini не передаётся.")
        await _say(msg, "\n".join(stages))
        return
    stages.append("4. Очередь: публикация готова к классификации")

    if mock:
        classification = {"index": 0, "is_event": True, "event_type": "special_dividend",
                          "severity": "medium", "confidence": 0.95,
                          "summary": "Фонд объявил квартальное распределение дохода (mock-тест конвейера).",
                          "impact": "Диагностическое событие, влияния нет.",
                          "event_date": str(datetime.now(MSK).date()), "status": "confirmed",
                          "action_required": False, "key_parameters": []}
        stages.append("5. Gemini: пропущен (mock), использован предсказуемый JSON · стоимость $0.00000")
    else:
        classifications, usage, failed = await llm.classify_publications(
            monitor.llm, [{"index": 0, **pub}])
        if failed or 0 not in classifications:
            stages.append("5. Gemini: сбой вызова — проверьте ключ и модель (/cost, логи)")
            await _say(msg, "\n".join(stages))
            return
        classification = classifications[0]
        stages.append(f"5. Gemini: {usage.calls} вызов, токены {usage.input_tokens}+{usage.output_tokens}, "
                      f"${usage.cost_usd:.5f}")
        db.record_llm_usage(monitor.llm.name, monitor.llm.model, usage.calls,
                            usage.input_tokens, usage.output_tokens, usage.cost_usd, 0)
    accepted, reason = classification_ok(classification)
    stages.append(f"6. Классификация: {json.dumps(classification, ensure_ascii=False)[:200]}")
    if not accepted:
        stages.append(f"   Отклонено: {reason}")
        await _say(msg, "\n".join(stages))
        return
    event = _normalize_event(asset["code"], {
        **classification, "title": pub["title"],
        "sources": [{"name": "pipetest", "url": pub["url"]}]})
    event["is_test"] = 1
    row_id = db.save_event(event)
    if not row_id:
        stages.append("7. Событие: дубликат, не записано")
        await _say(msg, "\n".join(stages))
        return
    event["id"] = row_id
    db.mark_sent(event["fingerprint"])
    stages.append(f"7. Событие записано: id={row_id}, is_test=1 (в рабочий /events не попадает)")
    stages.append("8. Форматирование и отправка ↓")
    await _say(msg, "\n".join(stages))
    await reply_html(msg, formatters.format_event_short(event, asset),
                     reply_markup=formatters.event_details_button(row_id))


DAILY_SUMMARY_KEY = "daily_summary"

_SUMMARY_PROMPT = """Составь краткую сводку дня для команды мониторинга корпоративных событий.
Пиши по-русски, деловым языком, 5–10 коротких строк обычного текста (без markdown и HTML).
Структура: 1) общая картина дня одной фразой; 2) главные темы публикаций, которые анализировались
(сгруппируй похожие); 3) события, если были; 4) что было отклонено и почему (одной-двумя фразами);
5) на что обратить внимание завтра, если есть кандидаты на грани порога.
Только факты из данных, ничего не выдумывай. Данные дня (JSON):
"""


async def build_daily_summary() -> str:
    """Собирает саммари дня: цифры локально, связный текст — Gemini (с фолбэком без него)."""
    data = db.daily_summary_data(hours=24)
    narrative = None
    try:
        prompt_payload = {
            "проверок": data["scans"],
            "статусы_публикаций": data["status_counts"],
            "анализировала_модель": [
                {"заголовок": (a.get("title") or "")[:120], "источник": a.get("source"),
                 "актив": a.get("best_asset"), "итог": a.get("llm_result")}
                for a in data["llm_seen"]],
            "события": [
                {"актив": e.get("asset_code"), "тип": e.get("event_type"),
                 "заголовок": (e.get("title") or "")[:120]} for e in data["events"]],
            "кандидаты_на_грани": [
                {"заголовок": (a.get("title") or "")[:100], "актив": a.get("best_asset"),
                 "score": a.get("best_score")} for a in data["near_miss"]],
        }
        narrative, usage = await monitor.llm.generate(
            _SUMMARY_PROMPT + json.dumps(prompt_payload, ensure_ascii=False))
        db.record_llm_usage(monitor.llm.name, monitor.llm.model, usage.calls,
                            usage.input_tokens, usage.output_tokens, usage.cost_usd, 0)
        health.check_llm_health(True)
    except Exception as exc:
        log.exception("Gemini-саммари не удалось, отправляю только цифры")
        a = health.check_llm_health(False, f"{type(exc).__name__}: {exc}")
        if a: health.pending_alerts.append(a)
    return formatters.format_daily_summary(data, narrative)


async def build_daily_workbook() -> tuple[bytes, str, str] | None:
    """Excel-детализация дня (файл, имя, подпись); при сбое — None, сводка уходит без файла.
    Перед сборкой Gemini переводит заголовки публикаций периода (один раз, с кэшем в БД);
    сбой перевода файл не отменяет — колонка перевода остаётся пустой."""
    from app import daily_report
    try:
        counts = await daily_report.translate_titles(monitor.llm, 24)
        if counts["calls"]:
            db.record_llm_usage(monitor.llm.name, monitor.llm.model, counts["calls"],
                                counts["input_tokens"], counts["output_tokens"],
                                counts["cost_usd"], 0)
            log.info("Перевод заголовков для отчёта: %d из %d, вызовов %d",
                     counts["translated"], counts["requested"], counts["calls"])
    except Exception:
        log.exception("Перевод заголовков для Excel-отчёта не удался")
    try:
        content, counts = await asyncio.to_thread(daily_report.build_workbook, 24)
        return content, daily_report.report_filename(), daily_report.caption(counts)
    except Exception:
        log.exception("Не удалось построить Excel-отчёт дня")
        return None


async def send_workbook_tg(bot, chat_id: int, workbook: tuple[bytes, str, str]) -> None:
    content, filename, text = workbook
    await bot.send_document(chat_id=chat_id, document=InputFile(content, filename=filename),
                            caption=text, disable_notification=True)


async def send_daily_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ежедневная сводка в 19:00 МСК всем получателям + Excel-детализация дня."""
    from app.bot import notification_recipients
    if db.get_setting(DAILY_SUMMARY_KEY, "1") != "1":
        return
    summary = await build_daily_summary()
    workbook = await build_daily_workbook()
    for chat_id in notification_recipients():
        try:
            await send_html_message(context.application.bot, chat_id, summary)
            if workbook:
                await send_workbook_tg(context.application.bot, chat_id, workbook)
        except Exception:
            log.warning("Не удалось отправить дневное саммари получателю %s", chat_id)
    now = datetime.now(MSK)
    if emailer.is_configured() and db.list_email_recipients():
        attachments = [(workbook[1], workbook[0], emailer.XLSX_MIME)] if workbook else None
        ok = await emailer.send_email(
            f"🗞 Итоги дня мониторинга — {now.day:02d}.{now.month:02d}.{now.year}",
            summary + (f"\n\n{workbook[2]}" if workbook else ""), attachments=attachments)
        a = health.check_delivery("email", "daily_summary",
                                  None if ok else RuntimeError("отправка не удалась, см. логи"))
        # check_delivery при успехе возвращает запись «восстановлено» (без severity) —
        # она идёт в другую очередь, иначе format_alert падает с KeyError.
        if a and a.get("severity"):
            health.pending_alerts.append(a)
        elif a:
            health.pending_resolved.append(a)
    await notify_health(context.application.bot)


CREDIT_DIGEST_KEY = "credit_digest"
CREDIT_DIGEST_TIME = dt_time(19, 5, tzinfo=MSK)

_CREDIT_PROMPT = """Составь краткий обзор кредитного риска за сутки для команды мониторинга эмитентов.
Пиши по-русски, деловым языком, 3–6 коротких строк обычного текста (без markdown и HTML).
Опирайся только на перечисленные события: какие эмитенты получили негативные сигналы
(понижение рейтинга, негативный прогноз или пересмотр, дефолт, реструктуризация, нарушение
условий долга, банкротство), какие — позитивные, и есть ли у эмитента повторные сигналы за 30 дней.
Не выдумывай факты, рейтинги и даты, не оценивай вероятность дефолта и не давай инвестиционных
рекомендаций. Данные (JSON):
"""


def _credit_payload(e: dict) -> dict:
    return {"эмитент": e.get("asset_code"), "тип": formatters.event_type_ru(e.get("event_type")),
            "агентство": e.get("rating_agency"), "суть": (e.get("summary_ru") or e.get("title") or "")[:300],
            "параметры": formatters._key_parameters(e)[:6], "обнаружено": e.get("detected_at")}


async def build_credit_digest() -> tuple[str, int]:
    """Сводка кредитного риска (текст, число событий за сутки). Обзор пишет Gemini только
    при наличии событий; при сбое модели сводка уходит без него."""
    day = db.credit_events_since(24, credit.CREDIT_TYPES)
    month = db.credit_events_since(24 * 30, credit.CREDIT_TYPES)
    narrative = None
    if day:
        try:
            payload = {"за_сутки": [_credit_payload(e) for e in day[:40]],
                       "за_30_дней": [_credit_payload(e) for e in month[:80]]}
            narrative, usage = await monitor.llm.generate(
                _CREDIT_PROMPT + json.dumps(payload, ensure_ascii=False))
            db.record_llm_usage(monitor.llm.name, monitor.llm.model, usage.calls,
                                usage.input_tokens, usage.output_tokens, usage.cost_usd, 0)
            health.check_llm_health(True)
        except Exception as exc:
            log.exception("Обзор кредитного риска от Gemini не удался, отправляю только события")
            a = health.check_llm_health(False, f"{type(exc).__name__}: {exc}")
            if a: health.pending_alerts.append(a)
    issuers = db.count_assets_by_type(credit.CREDIT_INSTRUMENT_TYPES)
    return formatters.format_credit_digest(day, month, issuers, narrative), len(day)


async def send_credit_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ежедневная сводка кредитного риска в 19:05 МСК: тем же получателям и по тем же
    каналам, что события (Telegram администратору и подписчикам, почта)."""
    from app.bot import notification_recipients
    if db.get_setting(CREDIT_DIGEST_KEY, "1") != "1":
        return
    text, count = await build_credit_digest()
    for chat_id in notification_recipients():
        try:
            await send_html_message(context.application.bot, chat_id, text, silent=not count)
        except Exception:
            log.warning("Не удалось отправить сводку кредитного риска получателю %s", chat_id)
    if emailer.is_configured() and db.list_email_recipients():
        now = datetime.now(MSK)
        ok = await emailer.send_email(
            f"💳 Кредитный риск: сводка дня — {now.day:02d}.{now.month:02d}.{now.year}", text)
        a = health.check_delivery("email", "credit_digest",
                                  None if ok else RuntimeError("отправка не удалась, см. логи"))
        if a and a.get("severity"):
            health.pending_alerts.append(a)
        elif a:
            health.pending_resolved.append(a)
    await notify_health(context.application.bot)


async def credit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/credit — сводка кредитного риска сейчас; /credit on|off — ежедневная рассылка (админ)."""
    from app.bot import authorized, guard, viewer_guard
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "вкл", "off", "выкл"):
        if not await guard(update):
            return
        enabled = arg in ("on", "вкл")
        db.set_setting(CREDIT_DIGEST_KEY, "1" if enabled else "0")
        await update.effective_message.reply_text(
            "✅ Ежедневная сводка кредитного риска в 19:05 МСК включена (для всех получателей)."
            if enabled else "🔕 Ежедневная сводка кредитного риска выключена. Включить: /credit on")
        return
    if not await viewer_guard(update):
        return
    progress = await update.effective_message.reply_text("Готовлю сводку кредитного риска…")
    text, _ = await build_credit_digest()
    try:
        await progress.delete()
    except Exception:
        pass
    await reply_html(update.effective_message, text)
    if authorized(update) and db.get_setting(CREDIT_DIGEST_KEY, "1") != "1":
        await update.effective_message.reply_text("Ежедневная рассылка сводки выключена. Включить: /credit on")


async def startup_selfcheck(app: Application) -> None:
    """После рестарта: сообщить администратору о состоянии базы и открытых проблемах.
    Пустая база при заданном DB_PATH — признак того, что данные не персистентны."""
    from pathlib import Path as _P
    try:
        restored = health.rehabilitate_sources()
        for msg in restored:
            log.info("Реабилитация: %s", msg)
    except Exception as exc:
        log.exception("Реабилитация источников не удалась — продолжаем запуск")
        restored = []
        rehab_error = str(exc)[:200]
    else:
        rehab_error = ""
    stats = db.db_stats()
    subs = len(db.list_subscribers())
    mails = len(db.list_email_recipients())
    lines = ["🔄 <b>Сервис перезапущен</b>",
             f"База: <code>{stats['path']}</code>",
             f"Активов: {stats['assets']} · событий: {stats['events']} · проверок в истории: {stats['scan_runs']}",
             f"Подписчиков TG: {subs} · email-адресов: {mails}"]
    if restored:
        lines.append("♻️ Возвращены в мониторинг: " + str(len(restored)) + " источников (обход антибот-защиты)")
    if rehab_error:
        lines.append(f"⚠️ Реабилитация источников не удалась: <code>{html.escape(rehab_error)}</code> — повторите /rehab")
    on_volume = _P(settings.db_path).is_absolute() and str(settings.db_path).startswith("/data")
    if not settings.database_url and not on_volume:
        lines.append("⚠️ DB_PATH не указывает на /data — на Railway база НЕ переживёт деплой. "
                     "Подключите Volume и задайте DB_PATH=/data/monitor.db.")
    if stats["scan_runs"] == 0 and subs == 0:
        lines.append("⚠️ База пустая: похоже, это первый запуск или данные были потеряны. "
                     "Проверьте /users и /emails, при необходимости добавьте получателей заново.")
    open_ = health.open_incidents()
    if open_:
        lines.append(f"Открытых проблем: {len(open_)} — /health")
    try:
        await send_html_message(app.bot, settings.admin_telegram_id, "\n".join(lines), silent=True)
    except Exception:
        log.exception("Не удалось отправить стартовый отчёт")


async def watchdog(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сторожевой таймер: раз в 15 минут проверяет, что плановые проверки живы,
    и досылает накопленные алерты (например, из рассылок)."""
    interval = int(db.get_setting("interval_minutes", str(settings.scan_interval_minutes)))
    if db.get_setting("paused", "0") == "1":
        health.resolve("scheduler", "stale")
        return
    a = health.check_scheduler(interval)
    await notify_health(context.application.bot, [a] if a else None)


async def rehab_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Реабилитация источников по требованию: вернуть отключённые, починить URL."""
    from app.bot import guard
    if not await guard(update):
        return
    msg = update.effective_message
    try:
        messages = health.rehabilitate_sources()
    except Exception as exc:
        await reply_html(msg, f"❌ Реабилитация не удалась: <code>{html.escape(str(exc)[:300])}</code>")
        return
    if not messages:
        await reply_html(msg, "♻️ Реабилитация: всё уже в порядке, менять нечего.")
        return
    await reply_html(msg, "♻️ <b>Реабилитация источников</b>\n" +
                     "\n".join(f"• {html.escape(m)}" for m in messages))


async def health_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/health — состояние сервиса и открытые проблемы."""
    from app.bot import guard
    if not await guard(update):
        return
    interval = int(db.get_setting("interval_minutes", str(settings.scan_interval_minutes)))
    await reply_html(update.effective_message, health.format_health_report(interval))


async def summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/summary — сводка дня сейчас; /summary on|off — ежедневная рассылка в 19:00 МСК."""
    from app.bot import guard
    if not await guard(update):
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "вкл"):
        db.set_setting(DAILY_SUMMARY_KEY, "1")
        await update.effective_message.reply_text("✅ Ежедневное саммари в 19:00 МСК включено (для всех получателей).")
        return
    if arg in ("off", "выкл"):
        db.set_setting(DAILY_SUMMARY_KEY, "0")
        await update.effective_message.reply_text("🔕 Ежедневное саммари выключено. Включить: /summary on")
        return
    progress = await update.effective_message.reply_text("Готовлю сводку дня…")
    text = await build_daily_summary()
    try:
        await progress.delete()
    except Exception:
        pass
    await reply_html(update.effective_message, text)
    workbook = await build_daily_workbook()
    if workbook:
        await send_workbook_tg(context.bot, update.effective_chat.id, workbook)


async def test_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/testbroadcast — тестовое сообщение всем получателям с отчётом о доставке."""
    from app.bot import guard, notification_recipients
    if not await guard(update):
        return
    recipients = notification_recipients()
    results = []
    for chat_id in recipients:
        try:
            await context.application.bot.send_message(
                chat_id=chat_id,
                text="🔧 Тестовая рассылка Corporate Events Monitor: если вы видите это "
                     "сообщение, уведомления о событиях и отчёты до вас доходят.")
            results.append(f"✅ {chat_id} — доставлено")
        except Exception as exc:
            results.append(f"❌ {chat_id} — {type(exc).__name__}: {str(exc)[:80]}")
    await update.effective_message.reply_text(
        f"Тестовая рассылка ({len(recipients)} получателей: админ + подписчики):\n"
        + "\n".join(results)
        + "\n\nЕсли получателей меньше, чем ожидали — проверьте /users: подписчики "
          "хранятся в базе того сервера, где работает бот.")


def _redact(text: str) -> str:
    return redact(text)


async def _say(message, text: str) -> None:
    for i in range(0, len(text), 3500):
        await message.reply_text(text[i:i + 3500], disable_web_page_preview=True)


async def debug_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Поэтапная диагностика для одного актива: идентификаторы → источники →
    воронка публикаций → лучшие совпадения со скорингом → LLM."""
    from app.bot import guard
    if not await guard(update):
        return
    msg = update.effective_message
    query_text = " ".join(context.args).strip()
    if not query_text:
        await msg.reply_text("Формат: /debugscan АКТИВ — код, тикер, алиас или имя")
        return
    asset = await resolve_or_reply(update, query_text)
    if not asset:
        return

    profiles = matcher.build_profiles(db.list_assets(enabled_only=True), db.list_matcher_rules())
    profile = next(p for p in profiles if p.code == asset["code"])

    # Этап 1. Идентификаторы актива.
    ambiguous = sorted(set(profile.tickers) & matcher.AMBIGUOUS_TICKERS)
    lines = [
        "Этап 1. Идентификаторы актива",
        f"contract_code: {asset['code']}",
        f"underlying_ticker: {asset.get('underlying_ticker') or 'NULL'}",
        f"full_name: {asset['name']}",
        f"issuer: {asset.get('issuer_name') or 'NULL'} · provider: {asset.get('fund_provider') or 'NULL'}",
        f"ISIN: {asset.get('isin') or 'NULL'} · CUSIP: {asset.get('cusip') or 'NULL'} · "
        f"CIK: {asset.get('cik') or 'NULL'} · LEI: {asset.get('lei') or 'NULL'}",
        f"Имена для сопоставления: {'; '.join(profile.names)}",
        f"Алиасы: {', '.join(profile.long_aliases + profile.mid_aliases) or 'нет'}",
        f"Тикеры: {', '.join(profile.tickers) or 'нет'}"
        + (f" (неоднозначные, требуют контекста: {', '.join(ambiguous)})" if ambiguous else ""),
        "Заполнить недостающее: /setid " + asset["code"] + " | cik | 0000884394",
    ]
    await _say(msg, "\n".join(lines))

    # Этап 2. Источники: персональные (owned) и глобальные.
    all_sources = db.list_source_defs(enabled_only=True)
    own = [s for s in all_sources if asset["code"] in s["subscribers"]]
    global_sources = [s for s in all_sources if not s["subscribers"]]
    s_lines = ["Этап 2. Источники",
               f"Персональные: {len(own)} · глобальные: {len(global_sources)}"]
    for s in own:
        owned = len(s["subscribers"]) <= 2
        s_lines.append(f"• [{s['type']}] {s['name']} — "
                       f"{'owned (+0.45 к скору)' if owned else 'общий, нужно текстовое совпадение'}")
    s_lines.append("Глобальные SEC/Nasdaq-фиды сопоставляются только по filer/имени, "
                   "подписка на них не даёт принадлежности.")
    await _say(msg, "\n".join(s_lines))

    if scan_lock.locked():
        await msg.reply_text("Обычная проверка уже выполняется, попробуйте позже.")
        return
    async with scan_lock:
        stats = ScanStats()
        # Этап 3. Публикации: воронка без записи в кэш (диагностика ничего не финализирует).
        try:
            publications = await monitor.collect_publications(own + global_sources, stats)
        except Exception as exc:
            await _say(msg, f"Этап 3. Ошибка получения публикаций: "
                            f"{type(exc).__name__}: {_redact(str(exc))[:400]}")
            return
        fetched_total = len(publications)
        fresh, cached = [], 0
        seen_urls: set[str] = set()
        for p in publications:
            uh, th = matcher.url_hash(p.get("url", "")), matcher.publication_title_hash(p)
            if uh in seen_urls:
                continue
            seen_urls.add(uh)
            if db.article_seen(uh, th):
                cached += 1
                continue
            fresh.append({**p, "url_hash": uh, "title_hash": th})
        keyword_pass = [p for p in fresh if matcher.keyword_gate(p, profiles)]
        scored = []
        for p in keyword_pass:
            results = matcher.match_publication(p, profiles)
            for_asset = next((r for r in results if r.asset_code == asset["code"]), None) \
                or matcher.match_one(p, profile)
            scored.append((p, for_asset, results))
        by_conf = {"high": [], "medium": [], "low": [], "none": []}
        for p, r, _ in scored:
            by_conf[r.confidence].append((p, r))
        await _say(msg, "\n".join([
            "Этап 3. Публикации (воронка)",
            f"fetched_total: {fetched_total} (RSS: {stats.rss_publications}, "
            f"HTML: {stats.html_publications})",
            f"after_cache (новых): {len(fresh)} · в кэше: {cached}",
            f"after_keywords: {len(keyword_pass)}",
            f"matched_to_{asset['code']}: high {len(by_conf['high'])} · "
            f"medium {len(by_conf['medium'])} · low {len(by_conf['low'])} · "
            f"unmatched {len(by_conf['none'])}",
        ]))

        # Этап 4. Топ-10 ближайших совпадений с объяснением.
        top = sorted(scored, key=lambda x: x[1].score, reverse=True)[:10]
        t_lines = ["Этап 4. Лучшие совпадения (топ-10)"]
        for p, r, results in top:
            verdict = ("прошло" if r.confidence in ("high", "medium")
                       else f"не прошло порог {matcher.MEDIUM} (score {r.score:.2f})")
            t_lines.append(
                f"— {p['title'][:90]}\n"
                f"  score {r.score:.2f} [{r.confidence}] · {verdict}\n"
                f"  matched_by: {', '.join(r.matched_by) or '—'} · "
                f"terms: {', '.join(r.matched_terms) or '—'}"
                + (f" · отклонено: {', '.join(r.rejected_terms)}" if r.rejected_terms else ""))
        if not scored:
            t_lines.append("Нет новых публикаций после кэша и keyword-фильтра.")
        await _say(msg, "\n".join(t_lines))

        # Этап 5. LLM только для high/medium (как в обычном скане).
        mine = [{**p, "asset_codes": [asset["code"]]}
                for p, r in by_conf["high"] + by_conf["medium"]]
        if not mine:
            await _say(msg, "Этап 5. LLM: передавать нечего (нет high/medium совпадений).\n\n"
                            + stats.summary_ru())
            return
        from app import content
        if content.has_targets(mine):   # как в обычном скане: текст первоисточника площадки
            await content.enrich(monitor.http, mine)
        items = [{"index": i, "title": p["title"], "published_at": p.get("published_at"),
                  "source": p.get("source"), "url": p["url"], "text": p.get("text", ""),
                  "text_limit": p.get("text_limit")}
                 for i, p in enumerate(mine)]
        classifications, usage, failed = await llm.classify_publications(monitor.llm, items)
        stats.llm_calls += usage.calls
        stats.tokens_in += usage.input_tokens
        stats.tokens_out += usage.output_tokens
        stats.cost_usd += usage.cost_usd
        c_lines = [f"Этап 5. LLM: передано {len(items)}, батчей {usage.calls}, "
                   f"токены {usage.input_tokens}+{usage.output_tokens}, ${usage.cost_usd:.5f}"]
        if failed:
            c_lines.append(f"Сбой батчей: {len(failed)} публикаций останутся на следующий скан.")
        for i, p in enumerate(mine):
            if i in failed:
                continue
            c = classifications.get(i)
            c_lines.append(f"{i}) {p['title'][:70]}")
            c_lines.append("   " + (_redact(json.dumps(c, ensure_ascii=False)[:350]) if c else "нет ответа"))
            db.remember_article(p["url"], p["url_hash"], p.get("title_hash"),
                                p.get("published_at"), p.get("source"),
                                (c or {}).get("event_type", "no_response"),
                                status="llm_analyzed" if c else "fetched",
                                title=p.get("title"), text=p.get("text"))
            if not c:
                continue
            accepted, reason = classification_ok(c)
            if accepted:
                from app import credit
                reason = credit.rejection_reason(c.get("event_type"), asset.get("instrument_type"),
                                                 credit.normalize_agency(c.get("rating_agency")))
                accepted = not reason
            if not accepted:
                c_lines.append(f"   ✗ {reason}")
                stats.rejected += 1
                continue
            event = _normalize_event(asset["code"], {
                **c, "title": p["title"],
                "sources": [{"name": p.get("source"), "url": p["url"]}]})
            if db.event_exists(event["fingerprint"]):
                c_lines.append("   ≈ дубликат")
                stats.duplicates += 1
                continue
            from app.monitor import dedup_rule, is_semantic_duplicate
            if is_semantic_duplicate(event):
                c_lines.append(f"   ≈ семантический дубликат ({event['event_type']} по активу "
                               f"за {dedup_rule(event)[0]} дн. уже есть)")
                stats.duplicates += 1
                continue
            row_id = db.save_event(event)
            if row_id:
                event["id"] = row_id
                stats.saved += 1
                db.set_article_status(p["url_hash"], "event_created")
                c_lines.append(f"   ✓ записано событие id={row_id}")
                await reply_html(msg, formatters.format_event_short(event, asset),
                                 reply_markup=formatters.event_details_button(row_id))
                db.mark_sent(event["fingerprint"])
        if stats.llm_calls:
            db.record_llm_usage(monitor.llm.name, monitor.llm.model, stats.llm_calls,
                                stats.tokens_in, stats.tokens_out, stats.cost_usd, stats.cache_hits)
        await _say(msg, "\n".join(c_lines) + f"\n\nДиагностика завершена.\n\n{stats.summary_ru()}")


async def post_init(app: Application) -> None:
    from app import assets_sync
    # Пул потоков по умолчанию — до 32 потоков, у каждого своя malloc-арена;
    # разбор страниц и curl_cffi не требуют больше нескольких.
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=8, thread_name_prefix="worker"))
    db.init_db()
    root = Path(__file__).resolve().parent.parent
    # JSON-файлы — только начальная загрузка: источник истины — рабочая БД.
    db.seed_from_json(str(root / "data" / "assets.json"), str(root / "data" / "event_prompts.json"))
    # Рабочая методология: недостающие активы/ISIN/источники добавляются идемпотентно.
    underlyings = root / "underlyings_sources.md"
    if underlyings.exists():
        assets_sync.sync_from_md(underlyings)
    # Резервные каналы для каждого актива (SEC по CIK, Google News) — не блокируются.
    assets_sync.ensure_backup_sources()
    # Биржевые площадки (CME): общебиржевые изменения — политика данных, расчётные цены, сборы.
    assets_sync.ensure_venues()
    await setup_commands(app)
    app.bot_data["scheduled_scan"] = scheduled_scan
    if not settings.admin_telegram_id:
        log.warning("ADMIN_TELEGRAM_ID не задан — автоматические проверки не запланированы")
        return
    # Стартовая самопроверка: предупреждаем администратора, если база выглядит новой
    # (0 подписчиков и 0 проверок) — так выглядит потеря volume при деплое.
    await startup_selfcheck(app)
    interval = int(db.get_setting("interval_minutes", str(settings.scan_interval_minutes)))
    app.job_queue.run_repeating(scheduled_scan, interval=interval * 60, first=interval * 60, name="scheduled_scan")
    app.job_queue.run_daily(send_daily_summary, time=dt_time(19, 0, tzinfo=MSK), name="daily_summary")
    app.job_queue.run_daily(send_credit_digest, time=CREDIT_DIGEST_TIME, name="credit_digest")
    app.job_queue.run_repeating(watchdog, interval=15 * 60, first=15 * 60, name="watchdog")
    app.job_queue.run_once(push_dashboard, when=30, name="push_dashboard")
    log.info("Bot initialized with %s minute interval; daily summary at 19:00 MSK, "
             "credit digest at 19:05 MSK", interval)


async def push_dashboard(context: ContextTypes.DEFAULT_TYPE) -> None:
    """После запуска: дашборд получает события, не дожидаясь первой проверки."""
    await dashboard.push()


async def post_shutdown(app: Application) -> None:
    from app import postgres
    postgres.close_pool()


from telegram.error import Conflict as _TgConflict, NetworkError as _TgNetworkError, \
    RetryAfter as _TgRetryAfter, TimedOut as _TgTimedOut

TRANSIENT_TELEGRAM_ERRORS = (_TgNetworkError, _TgTimedOut, _TgRetryAfter)

try:
    from psycopg import OperationalError as _PgOperationalError
except ImportError:  # SQLite-режим без psycopg
    class _PgOperationalError(Exception):
        pass

# Окно перекрытия экземпляров при деплое: новый контейнер уже запущен, старый ещё
# опрашивает getUpdates и ловит Conflict. Это штатно и длится секунды — Conflict в
# первые минуты после старта не инцидент. Дольше — реально два экземпляра, сообщаем.
_PROCESS_STARTED_AT = time.monotonic()
CONFLICT_GRACE_SECONDS = 180


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Необработанное исключение в команде: логируем, отвечаем пользователю,
    администратору — health-алерт (с дедупликацией по типу ошибки)."""
    err = context.error
    # Кратковременные сетевые сбои самого Telegram (Bad Gateway, таймауты, rate-limit):
    # библиотека повторяет запрос сама, это не ошибка нашего кода — только лог.
    if isinstance(err, TRANSIENT_TELEGRAM_ERRORS):
        log.warning("Сетевой сбой Telegram (повтор автоматический): %s: %s",
                    type(err).__name__, str(err)[:200])
        return
    # Обрыв соединения с Postgres (AdminShutdown при перезапуске базы, сетевой сбой):
    # пул проверяет соединения и следующий запрос получит живое — это не инцидент.
    if isinstance(err, _PgOperationalError):
        log.warning("Соединение с базой оборвалось (временный сбой): %s: %s",
                    type(err).__name__, str(err)[:200])
        try:
            if isinstance(update, Update) and update.effective_message:
                await update.effective_message.reply_text(
                    "База данных была недоступна несколько секунд — повторите команду.")
        except Exception:
            pass
        return
    # Conflict сразу после старта — перекрытие экземпляров при деплое, не инцидент;
    # иначе прежняя запись воскресала при каждом деплое и висела в /health вечно.
    if (isinstance(err, _TgConflict)
            and time.monotonic() - _PROCESS_STARTED_AT < CONFLICT_GRACE_SECONDS):
        log.warning("Conflict getUpdates при старте (перекрытие деплоя, пройдёт само): %s",
                    str(err)[:200])
        return
    log.exception("Необработанная ошибка в обработчике", exc_info=err)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "Команда завершилась ошибкой — администратор уведомлён.")
    except Exception:
        pass
    a = health.report("bot", f"handler:{type(err).__name__}",
                      f"Ошибка в обработчике Telegram: {type(err).__name__}: {str(err)[:200]}",
                      severity="warning")
    await notify_health(context.application.bot, [a] if a else None)


def validate_settings() -> None:
    missing = []
    if not settings.telegram_bot_token: missing.append("TELEGRAM_BOT_TOKEN")
    if not settings.google_api_key: missing.append("GOOGLE_API_KEY")
    if missing:
        raise RuntimeError("Missing environment variables: " + ", ".join(missing))
    if not settings.tavily_api_key:
        log.warning("TAVILY_API_KEY не задан: резервный поиск (уровень 3) отключён")
    if not settings.admin_telegram_id:
        log.warning("ADMIN_TELEGRAM_ID не задан: доступна только команда /id. "
                    "Отправьте боту /id, запишите номер в .env и перезапустите.")


def main() -> None:
    validate_settings()
    app = (Application.builder().token(settings.telegram_bot_token)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("id", show_id))
    app.add_handler(CommandHandler("scan", manual_scan))
    app.add_handler(CommandHandler("fullscan", full_scan))
    app.add_handler(CommandHandler("cost", cost))
    app.add_handler(CommandHandler("list", list_assets))
    app.add_handler(CommandHandler("find", find_assets))
    app.add_handler(CommandHandler("add", add_asset))
    app.add_handler(CommandHandler("alias", add_alias_cmd))
    app.add_handler(CommandHandler("addsource", add_source))
    app.add_handler(CommandHandler("sources", sources_cmd))
    app.add_handler(CommandHandler("disablesource", disable_source))
    app.add_handler(CommandHandler("remove", remove_asset))
    app.add_handler(CommandHandler("interval", set_interval))
    app.add_handler(CommandHandler("pause", pause))
    app.add_handler(CommandHandler("resume", resume))
    app.add_handler(CommandHandler("digest", digest))
    app.add_handler(CommandHandler("events", events_history))
    app.add_handler(CommandHandler("event", show_event))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("debugscan", debug_scan))
    app.add_handler(CommandHandler("dbstats", dbstats))
    app.add_handler(CommandHandler("testevent", test_event))
    app.add_handler(CommandHandler("testreport", test_report))
    app.add_handler(CommandHandler("matchtest", match_test))
    app.add_handler(CommandHandler("unmatched", unmatched_cmd))
    app.add_handler(CommandHandler("match", match_cmd))
    app.add_handler(CommandHandler("ignorepublication", ignore_publication))
    app.add_handler(CommandHandler("setid", set_id_cmd))
    app.add_handler(CommandHandler("rematch", rematch))
    app.add_handler(CommandHandler("queue", queue_cmd))
    app.add_handler(CommandHandler("processqueue", process_queue))
    app.add_handler(CommandHandler("pipetest", pipe_test))
    app.add_handler(CommandHandler("deletetest", delete_test))
    app.add_handler(CommandHandler("deleteevent", delete_event_cmd))
    app.add_handler(CommandHandler("adduser", add_user))
    app.add_handler(CommandHandler("removeuser", remove_user))
    app.add_handler(CommandHandler("users", users))
    app.add_handler(CommandHandler("reports", reports_cmd))
    app.add_handler(CommandHandler("testbroadcast", test_broadcast))
    app.add_handler(CommandHandler("summary", summary_cmd))
    app.add_handler(CommandHandler("credit", credit_cmd))
    app.add_handler(CommandHandler("health", health_cmd))
    app.add_handler(CommandHandler("rehab", rehab_cmd))
    app.add_handler(CommandHandler("exportusers", export_recipients))
    app.add_handler(CommandHandler("importusers", import_users))
    app.add_handler(CommandHandler("addemail", add_email))
    app.add_handler(CommandHandler("removeemail", remove_email))
    app.add_handler(CommandHandler("emails", emails))
    app.add_handler(CommandHandler("testemail", test_email_cmd))
    app.add_handler(CommandHandler("scans", scans_history))
    app.add_handler(CommandHandler("articles", articles))
    app.add_handler(CallbackQueryHandler(event_callback, pattern=r"^event:\d+$"))
    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
