"""Telegram-only control plane for TITAN.

Uses long polling, so no public IP, domain, open inbound port, or webhook is
required. Only explicitly allowed chat IDs can read state; only admin chat IDs
can mutate settings or trigger scans.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, select

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.db.models import (
    Contract,
    FloorAlert,
    FloorSettings,
    JobRun,
    MarketAnomaly,
    MarketCondition,
    ShortTermSignal,
    Signal,
    SystemEvent,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.floors.config import PRESETS, settings_as_dict
from titan.modules.floors.service import apply_floor_preset
from titan.modules.monitoring.overview import latest_overview
from titan.modules.notifications.telegram import CATEGORIES, get_notification_settings
from titan.modules.short_term.service import get_short_term_settings, short_term_settings_dict
from titan.workers.jobs import (
    run_anomaly_monitor,
    run_floor_monitor,
    run_market_overview,
    run_short_term_signals,
)
from titan.workers.locks import JobLockManager, run_tracked_job

TELEGRAM_COMMANDS = [
    {"command": "status", "description": "وضعیت کلی سیستم"},
    {"command": "market", "description": "نمای بازار و شرایط فعال"},
    {"command": "floors", "description": "آخرین هشدارهای کف"},
    {"command": "short", "description": "سیگنال‌های کوتاه‌مدت فعال"},
    {"command": "signals", "description": "سیگنال‌های استراتژی معتبر"},
    {"command": "settings", "description": "تنظیمات موتورها و اعلان‌ها"},
    {"command": "scan", "description": "اسکن دستی: floor، short، market یا all"},
    {"command": "preset", "description": "پروفایل کف: SENSITIVE/BALANCED/STRICT"},
    {"command": "short_toggle", "description": "روشن/خاموش کردن موتور کوتاه‌مدت"},
    {"command": "floor_toggle", "description": "روشن/خاموش کردن موتور کف"},
    {"command": "notify", "description": "تنظیم اعلان: floor/market/trade on/off"},
    {"command": "id", "description": "نمایش Chat ID"},
    {"command": "help", "description": "راهنما"},
]

ADMIN_COMMANDS = {
    "scan",
    "settings",
    "preset",
    "short_toggle",
    "floor_toggle",
    "notify",
}

HELP_TEXT = """TITAN — دستیار تلگرامی

گزارش‌ها:
/status — وضعیت سیستم
/market — نمای بازار و شرایط فعال
/floors [STAGE] — هشدارهای کف
/short — سیگنال‌های کوتاه‌مدت
/signals — سیگنال‌های استراتژی معتبر
/settings — تنظیمات فعلی

مدیریت (فقط ادمین):
/scan floor|short|market|all
/preset SENSITIVE|BALANCED|STRICT
/short_toggle on|off
/floor_toggle on|off
/notify floor|market|trade on|off

/id — نمایش Chat ID
/help — این راهنما

هشدارها تحلیلی‌اند، نه سیگنال خرید/فروش قطعی."""


def split_message(text: str, limit: int = 4000) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit and current:
            chunks.append(current.rstrip())
            current = ""
        if len(line) > limit:
            if current:
                chunks.append(current.rstrip())
                current = ""
            chunks.extend(line[index : index + limit] for index in range(0, len(line), limit))
        else:
            current += line
    if current:
        chunks.append(current.rstrip())
    return chunks


class TelegramAPIError(RuntimeError):
    """Telegram error that deliberately excludes the token-bearing request URL."""


class TelegramCommandBot:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        toobit: ToobitPublicClient,
        locks: JobLockManager,
    ) -> None:
        self.settings = settings
        self.database = database
        self.toobit = toobit
        self.locks = locks
        self.log = get_logger("telegram-bot")
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.telegram_poll_timeout_seconds + 15, connect=10)
        )
        self._offset = 0
        self._stop = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._awaiting_chat_id: set[int] = set()

    @property
    def _api_root(self) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"

    @property
    def allowed_chats(self) -> set[int]:
        return set(self.settings.telegram_chat_ids) | set(self.settings.telegram_admin_chat_ids)

    @property
    def admin_chats(self) -> set[int]:
        return set(self.settings.telegram_admin_chat_ids or self.settings.telegram_chat_ids)

    async def _api(self, method: str, payload: dict[str, Any]) -> Any:
        try:
            response = await self._client.post(f"{self._api_root}/{method}", json=payload)
        except Exception as exc:
            raise TelegramAPIError(f"{method}: {type(exc).__name__}") from None
        if response.status_code >= 400:
            raise TelegramAPIError(f"{method}: HTTP {response.status_code}: {response.text[:200]}")
        body = response.json()
        if not body.get("ok"):
            raise TelegramAPIError(f"{method}: {str(body.get('description'))[:200]}")
        return body.get("result")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        chunks = split_message(text)
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if reply_markup is not None and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            await self._api("sendMessage", payload)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": split_message(text)[0],
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            await self._api("editMessageText", payload)
        except TelegramAPIError:
            await self.send_message(chat_id, text, reply_markup=reply_markup)

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        try:
            await self._api("answerCallbackQuery", payload)
        except TelegramAPIError:
            pass

    async def _load_offset(self) -> None:
        async with self.database.session() as session:
            row = await session.scalar(
                select(SystemEvent)
                .where(
                    SystemEvent.component == "telegram-bot",
                    SystemEvent.event_type == "UPDATE_OFFSET",
                )
                .order_by(SystemEvent.observed_at.desc())
                .limit(1)
            )
            if row is not None:
                self._offset = int((row.details or {}).get("offset", 0))

    async def _save_offset(self) -> None:
        now = datetime.now(tz=UTC)
        async with self.database.session() as session:
            row = await session.scalar(
                select(SystemEvent)
                .where(
                    SystemEvent.component == "telegram-bot",
                    SystemEvent.event_type == "UPDATE_OFFSET",
                )
                .order_by(SystemEvent.observed_at.desc())
                .limit(1)
            )
            if row is None:
                row = SystemEvent(
                    level="INFO",
                    component="telegram-bot",
                    event_type="UPDATE_OFFSET",
                    message="Telegram long-polling offset",
                    details={"offset": self._offset},
                )
                session.add(row)
            else:
                row.details = {"offset": self._offset}
                row.observed_at = now

    async def _discard_stale_updates(self) -> None:
        if self._offset:
            return
        updates = await self._api(
            "getUpdates",
            {"offset": -1, "limit": 1, "timeout": 0, "allowed_updates": ["message", "callback_query"]},
        )
        if updates:
            self._offset = int(updates[-1]["update_id"]) + 1
            await self._save_offset()

    async def run(self) -> None:
        await self._load_offset()
        try:
            await self._api("setMyCommands", {"commands": TELEGRAM_COMMANDS})
        except Exception as exc:
            self.log.warning("telegram_set_commands_failed", error=str(exc))
        try:
            await self._discard_stale_updates()
        except Exception as exc:
            self.log.warning("telegram_initial_poll_failed", error=str(exc))
        self.log.info("telegram_bot_started", allowed_chats=len(self.allowed_chats))
        try:
            while not self._stop.is_set():
                try:
                    updates = await self._api(
                        "getUpdates",
                        {
                            "offset": self._offset,
                            "timeout": self.settings.telegram_poll_timeout_seconds,
                            "allowed_updates": ["message", "callback_query"],
                        },
                    )
                    for update in updates or []:
                        self._offset = max(self._offset, int(update["update_id"]) + 1)
                        await self._save_offset()
                        try:
                            await self.handle_update(update)
                        except Exception as exc:
                            self.log.error(
                                "telegram_update_failed",
                                error=type(exc).__name__,
                                detail=str(exc)[:300],
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log.warning("telegram_poll_failed", error=str(exc))
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=5)
                    except TimeoutError:
                        pass
        finally:
            await self._client.aclose()
            self.log.info("telegram_bot_stopped")

    async def stop(self) -> None:
        self._stop.set()

    async def _is_admin(self, chat_id: int) -> bool:
        return chat_id in self.admin_chats

    def _main_menu_markup(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 وضعیت سیستم", "callback_data": "cb:status"},
                    {"text": "🌍 نمای بازار", "callback_data": "cb:market"},
                ],
                [
                    {"text": "📉 هشدارهای کف", "callback_data": "cb:floors"},
                    {"text": "⚡ سیگنال کوتاه‌مدت", "callback_data": "cb:short"},
                ],
                [
                    {"text": "🎯 سیگنال استراتژی", "callback_data": "cb:signals"},
                    {"text": "🔍 اسکن دستی", "callback_data": "cb:scan_menu"},
                ],
                [
                    {"text": "⚙️ تنظیمات و اعلان‌ها", "callback_data": "cb:settings"},
                ],
            ]
        }

    def _back_menu_markup(self) -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "🔙 بازگشت به منوی اصلی", "callback_data": "cb:menu"}]]}

    def _scan_menu_markup(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📉 اسکن کف", "callback_data": "cb:scan:floor"},
                    {"text": "⚡ اسکن کوتاه‌مدت", "callback_data": "cb:scan:short"},
                ],
                [
                    {"text": "🌍 اسکن بازار", "callback_data": "cb:scan:market"},
                    {"text": "🔄 اسکن همه", "callback_data": "cb:scan:all"},
                ],
                [{"text": "🔙 بازگشت به منوی اصلی", "callback_data": "cb:menu"}],
            ]
        }

    async def _settings_view(self) -> tuple[str, dict[str, Any]]:
        async with self.database.session() as session:
            notify = await get_notification_settings(session, self.settings)
            short_row = await get_short_term_settings(session)
            short = short_term_settings_dict(short_row) if short_row is not None else {"enabled": False}
            floor_row = await session.scalar(select(FloorSettings).limit(1))
            floor = (
                settings_as_dict(floor_row)
                if floor_row is not None
                else {"floor_engine_enabled": False, "preset": "BALANCED"}
            )

        def icon(val: bool) -> str:
            return "✅ روشن" if val else "❌ خاموش"

        atl_on = bool(notify["ATL_ALERTS"].enabled) if "ATL_ALERTS" in notify else False
        floor_alert_on = bool(notify["FLOOR_ALERTS"].enabled) if "FLOOR_ALERTS" in notify else False
        trade_on = bool(notify["TRADE_SIGNALS"].enabled) if "TRADE_SIGNALS" in notify else False
        anom_on = bool(notify["MARKET_ANOMALIES"].enabled) if "MARKET_ANOMALIES" in notify else False
        short_on = bool(short.get("enabled", False))
        floor_eng_on = bool(floor.get("floor_engine_enabled", False))

        text = (
            "⚙️ تنظیمات سیستم و اعلان‌ها\n\n"
            f"🔔 هشدارهای کف تاریخی (ATL): {icon(atl_on)}\n"
            f"📉 هشدارهای کف بازار: {icon(floor_alert_on)}\n"
            f"🎯 سیگنال‌های معاملاتی: {icon(trade_on)}\n"
            f"⚠️ ناهنجاری‌های بازار: {icon(anom_on)}\n\n"
            f"⚡ موتور کوتاه‌مدت: {icon(short_on)}\n"
            f"📉 موتور کف: {icon(floor_eng_on)}\n"
            f"🎚 پروفایل کف: {floor.get('preset', 'BALANCED')}"
        )
        markup = {
            "inline_keyboard": [
                [{"text": f"🔔 هشدار ATL: {icon(atl_on)}", "callback_data": "cb:notify:ATL_ALERTS"}],
                [{"text": f"📉 هشدار کف: {icon(floor_alert_on)}", "callback_data": "cb:notify:FLOOR_ALERTS"}],
                [
                    {
                        "text": f"🎯 سیگنال معاملاتی: {icon(trade_on)}",
                        "callback_data": "cb:notify:TRADE_SIGNALS",
                    }
                ],
                [
                    {
                        "text": f"⚠️ ناهنجاری بازار: {icon(anom_on)}",
                        "callback_data": "cb:notify:MARKET_ANOMALIES",
                    }
                ],
                [
                    {"text": f"⚡ موتور کوتاه‌مدت: {icon(short_on)}", "callback_data": "cb:toggle:short"},
                    {"text": f"📉 موتور کف: {icon(floor_eng_on)}", "callback_data": "cb:toggle:floor"},
                ],
                [
                    {"text": "حساس", "callback_data": "cb:preset:SENSITIVE"},
                    {"text": "متعادل", "callback_data": "cb:preset:BALANCED"},
                    {"text": "سخت‌گیرانه", "callback_data": "cb:preset:STRICT"},
                ],
                [{"text": "➕ افزودن کاربر (Chat ID)", "callback_data": "cb:add_chat"}],
                [{"text": "🔙 بازگشت به منوی اصلی", "callback_data": "cb:menu"}],
            ]
        }
        return text, markup

    async def handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        cq_id = str(callback_query.get("id") or "")
        data = str(callback_query.get("data") or "")
        message = callback_query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        if chat_id is None or message_id is None:
            return
        chat_id = int(chat_id)
        message_id = int(message_id)

        if chat_id not in self.allowed_chats:
            await self.answer_callback_query(cq_id, "دسترسی مجاز نیست.")
            return

        if data == "cb:menu":
            await self.answer_callback_query(cq_id)
            await self.edit_message_text(
                chat_id,
                message_id,
                "🤖 منوی اصلی TITAN\nلطفاً گزینه مورد نظر را انتخاب کنید:",
                reply_markup=self._main_menu_markup(),
            )
            return

        report_handlers = {
            "cb:status": self._status_text,
            "cb:market": self._market_text,
            "cb:floors": self._floors_text,
            "cb:short": self._short_text,
            "cb:signals": self._signals_text,
        }
        if data in report_handlers:
            await self.answer_callback_query(cq_id)
            text = await report_handlers[data]("")
            await self.edit_message_text(chat_id, message_id, text, reply_markup=self._back_menu_markup())
            return

        if data == "cb:settings":
            if chat_id not in self.admin_chats:
                await self.answer_callback_query(cq_id, "این بخش فقط برای ادمین است.")
                return
            await self.answer_callback_query(cq_id)
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data == "cb:scan_menu":
            await self.answer_callback_query(cq_id)
            await self.edit_message_text(
                chat_id, message_id, "🔍 انتخاب نوع اسکن دستی:", reply_markup=self._scan_menu_markup()
            )
            return

        if chat_id not in self.admin_chats:
            await self.answer_callback_query(cq_id, "این بخش فقط برای ادمین است.")
            return

        if data.startswith("cb:notify:"):
            category = data.split(":", 2)[2]
            async with self.database.session() as session:
                current = await get_notification_settings(session, self.settings)
                setting_row = current.get(category)
                if setting_row is not None:
                    setting_row.enabled = not bool(setting_row.enabled)
            await self.answer_callback_query(cq_id, "به‌روزرسانی شد.")
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data == "cb:toggle:short":
            async with self.database.session() as session:
                short_row = await get_short_term_settings(session)
                if short_row is not None:
                    short_row.enabled = not short_row.enabled
            await self.answer_callback_query(cq_id, "تغییر وضعیت انجام شد.")
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data == "cb:toggle:floor":
            async with self.database.session() as session:
                floor_row = await session.scalar(select(FloorSettings).limit(1))
                if floor_row is not None:
                    floor_row.is_active = not floor_row.is_active
            await self.answer_callback_query(cq_id, "تغییر وضعیت انجام شد.")
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data.startswith("cb:preset:"):
            preset_name = data.split(":", 2)[2]
            await self._preset(preset_name)
            await self.answer_callback_query(cq_id, f"پروفایل {preset_name} اعمال شد.")
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data == "cb:add_chat":
            self._awaiting_chat_id.add(chat_id)
            await self.answer_callback_query(cq_id)
            await self.edit_message_text(
                chat_id,
                message_id,
                "👤 لطفاً Chat ID عددی کاربر مورد نظر را ارسال کنید:\n(برای لغو، /menu را بزنید)",
                reply_markup=self._back_menu_markup(),
            )
            return

        if data.startswith("cb:scan:"):
            target = data.split(":", 2)[2]
            await self.answer_callback_query(cq_id, f"اسکن {target} شروع شد.")
            await self.edit_message_text(
                chat_id,
                message_id,
                f"⏳ اسکن {target} شروع شد؛ نتیجه پس از اتمام ارسال می‌شود.",
                reply_markup=self._back_menu_markup(),
            )
            self._start_task(self._scan_and_report(chat_id, target))
            return

    async def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self.handle_callback_query(update["callback_query"])
            return
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = str(message.get("text") or "").strip()
        if chat_id is None or not text:
            return
        chat_id = int(chat_id)
        if chat_id in self._awaiting_chat_id and not text.startswith("/"):
            self._awaiting_chat_id.discard(chat_id)
            try:
                new_chat_id = int(text.strip())
            except ValueError:
                await self.send_message(
                    chat_id,
                    "❌ Chat ID نامعتبر است. لطفاً فقط عدد وارد کنید.",
                    reply_markup=self._back_menu_markup(),
                )
                return
            # Adding a notification recipient does not grant bot or admin access.
            async with self.database.session() as session:
                notify_map = await get_notification_settings(session, self.settings)
                for row in notify_map.values():
                    existing = list(row.chat_ids or self.settings.telegram_chat_ids)
                    if new_chat_id not in existing:
                        row.chat_ids = [*existing, new_chat_id]
            await self.send_message(
                chat_id,
                f"✅ کاربر `{new_chat_id}` اضافه شد و از این پس پیام‌ها و سیگنال‌ها را دریافت می‌کند.",
                reply_markup=self._back_menu_markup(),
            )
            return
        self._awaiting_chat_id.discard(chat_id)
        command, _, args = text.partition(" ")
        command = command.split("@", 1)[0].lower().lstrip("/")
        if command == "id":
            await self.send_message(chat_id, f"Chat ID: `{chat_id}`")
            return
        if chat_id not in self.allowed_chats:
            await self.send_message(
                chat_id,
                f"این گفت‌وگو مجاز نیست. Chat ID: `{chat_id}`\n"
                "آن را در TITAN_TELEGRAM_CHAT_IDS یا TITAN_TELEGRAM_ADMIN_CHAT_IDS قرار دهید.",
            )
            return
        if command in ADMIN_COMMANDS and chat_id not in self.admin_chats:
            await self.send_message(chat_id, "این دستور فقط برای ادمین است.")
            return
        if command in {"start", "help", "menu"}:
            await self.send_message(
                chat_id,
                "🤖 منوی اصلی TITAN\nلطفاً گزینه مورد نظر را انتخاب کنید:",
                reply_markup=self._main_menu_markup(),
            )
            return
        if command == "settings":
            text, markup = await self._settings_view()
            await self.send_message(chat_id, text, reply_markup=markup)
            return
        handlers = {
            "status": self._status_text,
            "market": self._market_text,
            "floors": self._floors_text,
            "short": self._short_text,
            "signals": self._signals_text,
            "settings": self._settings_text,
        }
        if command in handlers:
            await self.send_message(chat_id, await handlers[command](args.strip()))
            return
        if command == "preset":
            await self.send_message(chat_id, await self._preset(args.strip()))
            return
        if command == "short_toggle":
            await self.send_message(chat_id, await self._short_toggle(args.strip()))
            return
        if command == "floor_toggle":
            await self.send_message(chat_id, await self._floor_toggle(args.strip()))
            return
        if command == "notify":
            await self.send_message(chat_id, await self._notify(args.strip()))
            return
        if command == "scan":
            target = args.strip().lower() or "all"
            if target not in {"floor", "short", "market", "all"}:
                await self.send_message(chat_id, "مقدار معتبر: floor، short، market یا all")
                return
            await self.send_message(chat_id, f"اسکن {target} شروع شد؛ نتیجه همین‌جا ارسال می‌شود.")
            self._start_task(self._scan_and_report(chat_id, target))
            return
        await self.send_message(chat_id, "دستور نامعتبر است. /help")

    def _start_task(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _status_text(self, _: str = "") -> str:
        async with self.database.session() as session:
            contracts = await session.scalar(
                select(func.count())
                .select_from(Contract)
                .where(Contract.is_active.is_(True), Contract.is_crypto.is_(True))
            )
            floors = await session.scalar(
                select(func.count())
                .select_from(FloorAlert)
                .where(FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"]))
            )
            shorts = await session.scalar(
                select(func.count())
                .select_from(ShortTermSignal)
                .where(ShortTermSignal.status.in_(["NEW", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
            )
            anomalies = await session.scalar(select(func.count()).select_from(MarketAnomaly))
            last_job = await session.scalar(select(JobRun).order_by(JobRun.started_at.desc()).limit(1))
        job_text = "ندارد"
        if last_job is not None:
            job_text = f"{last_job.job_name}: {last_job.status}"
        return (
            "وضعیت TITAN\n"
            f"قراردادهای کریپتو: {contracts or 0}\n"
            f"هشدارهای فعال کف: {floors or 0}\n"
            f"سیگنال‌های فعال کوتاه‌مدت: {shorts or 0}\n"
            f"ناهنجاری‌های ثبت‌شده: {anomalies or 0}\n"
            f"آخرین job: {job_text}"
        )

    async def _market_text(self, _: str = "") -> str:
        async with self.database.session() as session:
            overview = await latest_overview(session)
            conditions = (
                await session.scalars(
                    select(MarketCondition).order_by(MarketCondition.observed_at.desc()).limit(5)
                )
            ).all()
        if overview is None:
            return "هنوز snapshot بازار ثبت نشده است."
        lines = [
            "نمای بازار",
            f"زمان: {overview.observed_at.isoformat()}",
            f"قراردادها: {overview.contracts_observed} | صعودی: {overview.advancers} | "
            f"نزولی: {overview.decliners} | بدون تغییر: {overview.unchanged}",
            f"میانه تغییر: {overview.median_change_percent}%",
            f"BTC: {overview.btc_change_percent}% | ETH: {overview.eth_change_percent}%",
            f"Tickerهای stale: {overview.stale_tickers}",
        ]
        if conditions:
            lines.append("شرایط اخیر:")
            lines.extend(f"- {row.condition_type} | {row.severity} | {row.score}" for row in conditions)
        return "\n".join(lines)

    async def _floors_text(self, stage: str = "") -> str:
        conditions: list[Any] = [FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"])]
        if stage:
            conditions.append(FloorAlert.stage == stage.upper())
        async with self.database.session() as session:
            rows = (
                await session.execute(
                    select(FloorAlert, Contract)
                    .join(Contract, Contract.id == FloorAlert.contract_id)
                    .where(*conditions)
                    .order_by(FloorAlert.score.desc(), FloorAlert.last_updated_at.desc())
                    .limit(10)
                )
            ).all()
        if not rows:
            return "هشدار فعال کف پیدا نشد."
        lines = ["هشدارهای کف (۱۰ مورد برتر)"]
        for alert, contract in rows:
            lines.append(
                f"{contract.symbol} [{alert.timeframe}] {alert.stage}\n"
                f"  score={alert.score} zone={alert.floor_low}..{alert.floor_high} "
                f"price={alert.price} distance={alert.distance_percent}%"
            )
        return "\n".join(lines)

    async def _short_text(self, _: str = "") -> str:
        from zoneinfo import ZoneInfo

        async with self.database.session() as session:
            rows = (
                await session.execute(
                    select(ShortTermSignal, Contract)
                    .join(Contract, Contract.id == ShortTermSignal.contract_id)
                    .where(ShortTermSignal.status.in_(["NEW", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
                    .order_by(ShortTermSignal.signal_time.desc())
                    .limit(8)
                )
            ).all()
        if not rows:
            return "سیگنال فعال کوتاه‌مدت وجود ندارد."

        def fmt_num(val: Any) -> str:
            if val is None:
                return "-"
            s = f"{float(val):.8f}".rstrip("0").rstrip(".")
            return s or "0"

        tehran_tz = ZoneInfo("Asia/Tehran")
        lines = ["⚡ سیگنال‌های کوتاه‌مدت فعال\n"]
        for signal, contract in rows:
            dir_fa = "🟢 لانگ" if signal.direction == "LONG" else "🔴 شورت"
            sig_time = signal.signal_time.astimezone(tehran_tz).strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"{dir_fa} | {contract.symbol} [{signal.timeframe}]\n"
                f"📊 امتیاز: {float(signal.score):.1f} | وضعیت: {signal.status}\n"
                f"🎯 ورود: {fmt_num(signal.entry_low)} تا {fmt_num(signal.entry_high)}\n"
                f"🛑 حد ضرر: {fmt_num(signal.stop_loss)} | ✅ تارگت ۱: {fmt_num(signal.tp1)}\n"
                f"🕒 زمان (تهران): {sig_time}\n"
            )
        return "\n".join(lines)

    async def _signals_text(self, _: str = "") -> str:
        async with self.database.session() as session:
            rows = (
                await session.execute(
                    select(Signal, Contract)
                    .join(Contract, Contract.id == Signal.contract_id)
                    .where(Signal.status.in_(["PENDING", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
                    .order_by(Signal.created_at.desc())
                    .limit(10)
                )
            ).all()
        if not rows:
            return "سیگنال فعالِ استراتژی معتبر وجود ندارد."
        lines = ["سیگنال‌های استراتژی معتبر"]
        for signal, contract in rows:
            lines.append(
                f"{contract.symbol} [{signal.timeframe}] {signal.direction} "
                f"{signal.strategy_id} score={signal.signal_score} status={signal.status}"
            )
        return "\n".join(lines)

    async def _settings_text(self, _: str = "") -> str:
        async with self.database.session() as session:
            floor = await session.scalar(select(FloorSettings).order_by(FloorSettings.id).limit(1))
            short = await get_short_term_settings(session)
            categories = await get_notification_settings(session, self.settings)
        floor_data: dict[str, Any] = settings_as_dict(floor) if floor is not None else {"is_active": False}
        short_data: dict[str, Any] = (
            short_term_settings_dict(short) if short is not None else {"enabled": False}
        )
        short_timeframes = list(short_data.get("timeframes") or [])
        lines = [
            "تنظیمات",
            f"Floor: active={floor_data.get('is_active')} profile={floor_data.get('profile')} "
            f"min_score={floor_data.get('min_score')}",
            f"Short: enabled={short_data.get('enabled')} min_score={short_data.get('min_score')} "
            f"timeframes={','.join(short_timeframes)}",
            "اعلان‌ها:",
        ]
        for category in CATEGORIES:
            row = categories[category]
            lines.append(
                f"- {category}: enabled={row.enabled} min_score={row.min_score} "
                f"timeframes={row.timeframes or 'all'} stages={row.stages or 'all'}"
            )
        return "\n".join(lines)

    async def _preset(self, name: str) -> str:
        preset_name = name.upper()
        if preset_name not in PRESETS:
            return "پروفایل معتبر: SENSITIVE، BALANCED یا STRICT"
        async with self.database.session() as session:
            row = await apply_floor_preset(session, PRESETS[preset_name])
            return f"پروفایل کف روی {row.profile} قرار گرفت."

    async def _short_toggle(self, value: str) -> str:
        enabled = _parse_on_off(value)
        if enabled is None:
            return "نمونه: /short_toggle on یا /short_toggle off"
        async with self.database.session() as session:
            row = await get_short_term_settings(session)
            assert row is not None
            row.enabled = enabled
        return f"موتور کوتاه‌مدت {'روشن' if enabled else 'خاموش'} شد."

    async def _floor_toggle(self, value: str) -> str:
        enabled = _parse_on_off(value)
        if enabled is None:
            return "نمونه: /floor_toggle on یا /floor_toggle off"
        async with self.database.session() as session:
            row = await session.scalar(select(FloorSettings).order_by(FloorSettings.id).limit(1))
            if row is None:
                return "تنظیمات کف هنوز ساخته نشده است؛ یک اسکن اجرا کنید."
            row.is_active = enabled
        return f"موتور کف {'روشن' if enabled else 'خاموش'} شد."

    async def _notify(self, args: str) -> str:
        parts = args.lower().split()
        if len(parts) != 2 or parts[0] not in {"floor", "market", "trade"}:
            return "نمونه: /notify floor on"
        enabled = _parse_on_off(parts[1])
        if enabled is None:
            return "مقدار باید on یا off باشد."
        category = {"floor": "FLOOR_ALERTS", "market": "MARKET_ANOMALIES", "trade": "TRADE_SIGNALS"}[parts[0]]
        async with self.database.session() as session:
            rows = await get_notification_settings(session, self.settings)
            rows[category].enabled = enabled
            if enabled and not rows[category].chat_ids:
                rows[category].chat_ids = list(self.settings.telegram_chat_ids)
        return f"اعلان {category} {'روشن' if enabled else 'خاموش'} شد."

    async def _scan_and_report(self, chat_id: int, target: str) -> None:
        try:
            if target == "floor":
                result = await run_tracked_job(
                    self.database,
                    self.locks,
                    "floor-monitor",
                    lambda: run_floor_monitor(self.database, self.settings),
                    ttl_seconds=900,
                )
                if result.get("status") != "SUCCESS":
                    text = "اسکن کف انجام نشد؛ اجرای دیگری در حال انجام است."
                else:
                    details = result.get("result") or {}
                    if details.get("status") == "DISABLED":
                        await self.send_message(chat_id, "اسکن کف انجام نشد؛ موتور کف خاموش است.")
                        return
                    text = (
                        "اسکن کف تمام شد\n"
                        f"قراردادها: {details.get('batch_contracts', 0)}؛ "
                        f"سطوح: {details.get('levels_created', 0)}؛ هشدارها: {details.get('alerts', 0)}"
                    )
            elif target == "short":
                result = await run_tracked_job(
                    self.database,
                    self.locks,
                    "short-term-signals",
                    lambda: run_short_term_signals(self.database, self.settings),
                    ttl_seconds=300,
                )
                if result.get("status") != "SUCCESS":
                    text = "اسکن کوتاه‌مدت انجام نشد؛ اجرای دیگری در حال انجام است."
                else:
                    details = result.get("result") or {}
                    if details.get("status") == "DISABLED":
                        await self.send_message(chat_id, "اسکن کوتاه‌مدت انجام نشد؛ موتور کوتاه‌مدت خاموش است.")
                        return
                    text = (
                        "اسکن کوتاه‌مدت تمام شد\n"
                        f"قراردادها: {details.get('contracts_scanned', 0)}؛ "
                        f"سیگنال‌ها: {details.get('signals_created', 0)}"
                    )
            elif target == "market":
                overview = await run_tracked_job(
                    self.database,
                    self.locks,
                    "market-overview",
                    lambda: run_market_overview(self.database, self.settings),
                    ttl_seconds=300,
                )
                anomalies = await run_tracked_job(
                    self.database,
                    self.locks,
                    "market-anomalies",
                    lambda: run_anomaly_monitor(self.database, self.settings),
                    ttl_seconds=300,
                )
                overview_text = "انجام شد" if overview.get("status") == "SUCCESS" else "انجام نشد"
                anomaly_text = (
                    str((anomalies.get("result") or {}).get("anomalies", 0))
                    if anomalies.get("status") == "SUCCESS"
                    else "انجام نشد"
                )
                text = f"پایش بازار\nنمای بازار: {overview_text}؛ ناهنجاری‌ها: {anomaly_text}"
            else:
                floor = await run_tracked_job(
                    self.database,
                    self.locks,
                    "floor-monitor",
                    lambda: run_floor_monitor(self.database, self.settings),
                    ttl_seconds=900,
                )
                short = await run_tracked_job(
                    self.database,
                    self.locks,
                    "short-term-signals",
                    lambda: run_short_term_signals(self.database, self.settings),
                    ttl_seconds=300,
                )
                floor_text = (
                    str((floor.get("result") or {}).get("alerts", 0))
                    if floor.get("status") == "SUCCESS"
                    else "انجام نشد"
                )
                short_text = (
                    str((short.get("result") or {}).get("signals_created", 0))
                    if short.get("status") == "SUCCESS"
                    else "انجام نشد"
                )
                text = f"نتیجه اسکن\nهشدارهای کف: {floor_text}؛ سیگنال‌های کوتاه‌مدت: {short_text}"
            await self.send_message(chat_id, text)
        except Exception as exc:
            self.log.error("telegram_scan_failed", target=target, error=type(exc).__name__)
            await self.send_message(chat_id, f"اسکن {target} ناموفق بود: {type(exc).__name__}")


def _parse_on_off(value: str) -> bool | None:
    normalized = value.strip().lower()
    if normalized in {"on", "1", "true", "yes", "روشن"}:
        return True
    if normalized in {"off", "0", "false", "no", "خاموش"}:
        return False
    return None


__all__ = ["HELP_TEXT", "TELEGRAM_COMMANDS", "TelegramCommandBot", "split_message"]
