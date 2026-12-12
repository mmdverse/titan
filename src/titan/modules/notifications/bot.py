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
    JobRun,
    RuntimeState,
    Signal,
    SystemEvent,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.notifications.telegram import (
    get_notification_settings,
)
from titan.workers.locks import JobLockManager

TELEGRAM_COMMANDS = [
    {"command": "status", "description": "اوضاع ربات"},
    {"command": "signals", "description": "سیگنال‌های استراتژی"},
    {"command": "settings", "description": "تنظیمات و اعلان‌ها"},
    {"command": "notify", "description": "اعلان: trade on/off"},
    {"command": "id", "description": "دیدن Chat ID"},
    {"command": "help", "description": "راهنما"},
]

ADMIN_COMMANDS = {
    "settings",
    "preset",
    "floor_toggle",
    "notify",
}

HELP_TEXT = """بیا یه نگاهی بندازیم:
/status — اوضاع ربات
/signals — سیگنال‌های استراتژی
/settings — تنظیمات

کارای ادمین:
/notify trade on|off

/id — دیدن Chat ID
/help — همین راهنما

یادت باشه: هشدارها تحلیلن، نه دستور قطعی خرید یا فروش."""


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
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
            await self.send_message(chat_id, text, reply_markup=reply_markup)

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        if show_alert:
            payload["show_alert"] = True
        try:
            await self._api("answerCallbackQuery", payload)
        except TelegramAPIError:
            pass

    async def _load_offset(self) -> None:
        async with self.database.session() as session:
            state = await session.get(RuntimeState, "telegram_update_offset")
            if state is not None:
                self._offset = int((state.value or {}).get("offset", 0))
                return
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
            state = await session.get(RuntimeState, "telegram_update_offset")
            if state is None:
                state = RuntimeState(
                    key="telegram_update_offset", value={"offset": self._offset}, updated_at=now
                )
                session.add(state)
            else:
                state.value = {"offset": self._offset}
                state.updated_at = now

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
                    {"text": "📊 اوضاع ربات", "callback_data": "cb:status"},
                ],
                [
                    {"text": "🎯 سیگنال استراتژی", "callback_data": "cb:signals"},
                ],
                [
                    {"text": "⚙️ تنظیمات", "callback_data": "cb:settings"},
                ],
            ]
        }

    def _back_menu_markup(self) -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "🔙 منوی اصلی", "callback_data": "cb:menu"}]]}

    async def _settings_view(self) -> tuple[str, dict[str, Any]]:
        async with self.database.session() as session:
            notify = await get_notification_settings(session, self.settings)

        def icon(val: bool) -> str:
            return "✅ روشن" if val else "❌ خاموش"

        atl_on = bool(notify["ATL_ALERTS"].enabled) if "ATL_ALERTS" in notify else False
        trade_on = bool(notify["TRADE_SIGNALS"].enabled) if "TRADE_SIGNALS" in notify else False

        text = (
            "⚙️ تنظیمات ربات و اعلان‌ها\n\n"
            f"🔔 هشدارهای کف تاریخی (ATL): {icon(atl_on)}\n"
            f"🎯 سیگنال‌ها: {icon(trade_on)}\n"
            ""
        )
        markup = {
            "inline_keyboard": [
                [{"text": f"🔔 هشدار ATL: {icon(atl_on)}", "callback_data": "cb:notify:ATL_ALERTS"}],
                [
                    {
                        "text": f"🎯 سیگنال‌ها: {icon(trade_on)}",
                        "callback_data": "cb:notify:TRADE_SIGNALS",
                    }
                ],
                [{"text": "➕ افزودن کاربر", "callback_data": "cb:add_chat"}],
                [{"text": "🔙 منوی اصلی", "callback_data": "cb:menu"}],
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
            await self.answer_callback_query(cq_id, "به این بخش دسترسی نداری.")
            return

        if data.startswith("hunter-enter:") or data.startswith("hunter-skip:"):
            action, _, raw_id = data.partition(":")
            if not raw_id.isdigit():
                await self.answer_callback_query(cq_id, "سیگنال پیدا نشد.")
                return
            from titan.modules.notifications.telegram import (
                confirm_hunter_entry,
                dismiss_hunter_signal,
            )

            try:
                async with self.database.session() as session:
                    if action == "hunter-enter":
                        result = await confirm_hunter_entry(session, self.settings, int(raw_id))
                    else:
                        result = await dismiss_hunter_signal(
                            session, self.settings, int(raw_id), decision="SKIPPED"
                        )
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 — callback must never crash the bot
                self.log.error("hunter_decision_failed", action=action, error=type(exc).__name__)
                await self.answer_callback_query(cq_id, "یه خطای موقت پیش اومد؛ چند ثانیه دیگه دوباره بزن.")
                return
            status = result.get("status")
            if status == "ENTERED":
                await self.answer_callback_query(cq_id, "✅ ثبت شد؛ هر اتفاقی بیفته همین‌جا خبرت می‌دم. 🎯")
            elif status == "DISMISSED":
                await self.answer_callback_query(cq_id, "👌 باشه، حذف شد؛ پیگیری نمی‌شه.")
            elif status == "ALREADY_DECIDED":
                await self.answer_callback_query(cq_id, "قبلاً انتخابش کردی.", show_alert=True)
            elif status == "ALREADY_CLOSED":
                await self.answer_callback_query(
                    cq_id, "این سیگنال بسته شده؛ دیگه قابل انتخاب نیست.", show_alert=True
                )
            else:
                await self.answer_callback_query(cq_id, "سیگنال پیدا نشد.")
            return

        if data in {
            "cb:floors",
            "cb:toggle:floor",
            "cb:scan:floor",
            "cb:notify:FLOOR_ALERTS",
        } or data.startswith("cb:preset:"):
            await self.answer_callback_query(cq_id, "موتور قدیمی کف بازار حذف شده.")
            return

        if data == "cb:menu":
            await self.answer_callback_query(cq_id)
            await self.edit_message_text(
                chat_id,
                message_id,
                "منوی تایتان",
                reply_markup=self._main_menu_markup(),
            )
            return

        report_handlers = {
            "cb:status": self._status_text,
            "cb:signals": self._signals_text,
        }
        if data in report_handlers:
            await self.answer_callback_query(cq_id)
            text = await report_handlers[data]("")
            await self.edit_message_text(chat_id, message_id, text, reply_markup=self._back_menu_markup())
            return

        if data == "cb:settings":
            if chat_id not in self.admin_chats:
                await self.answer_callback_query(cq_id, "این بخش فقط برای ادمینه.")
                return
            await self.answer_callback_query(cq_id)
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if chat_id not in self.admin_chats:
            await self.answer_callback_query(cq_id, "این بخش فقط برای ادمینه.")
            return

        if data.startswith("cb:notify:"):
            category = data.split(":", 2)[2]
            async with self.database.session() as session:
                current = await get_notification_settings(session, self.settings)
                setting_row = current.get(category)
                if setting_row is not None:
                    setting_row.enabled = not bool(setting_row.enabled)
            await self.answer_callback_query(cq_id, "به‌روز شد.")
            text, markup = await self._settings_view()
            await self.edit_message_text(chat_id, message_id, text, reply_markup=markup)
            return

        if data == "cb:add_chat":
            self._awaiting_chat_id.add(chat_id)
            await self.answer_callback_query(cq_id)
            await self.edit_message_text(
                chat_id,
                message_id,
                "👤 Chat ID عددی کاربر رو بفرست:\n(برای لغو، /menu رو بزن)",
                reply_markup=self._back_menu_markup(),
            )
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
                    "❌ Chat ID درست نیست؛ فقط عدد بفرست.",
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
                f"✅ کاربر `{new_chat_id}` اضافه شد؛ از این به بعد پیام‌ها و سیگنال‌ها رو می‌گیره.",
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
                f"این چت دسترسی نداره. Chat ID: `{chat_id}`\n"
                "از ادمین بخواه این شناسه رو در TITAN_TELEGRAM_CHAT_IDS "
                "یا TITAN_TELEGRAM_ADMIN_CHAT_IDS بذاره.",
            )
            return
        if command in ADMIN_COMMANDS and chat_id not in self.admin_chats:
            await self.send_message(chat_id, "این دستور فقط برای ادمینه.")
            return
        if command in {"start", "help", "menu"}:
            await self.send_message(
                chat_id,
                "منوی تایتان",
                reply_markup=self._main_menu_markup(),
            )
            return
        if command == "settings":
            text, markup = await self._settings_view()
            await self.send_message(chat_id, text, reply_markup=markup)
            return
        handlers = {
            "status": self._status_text,
            "signals": self._signals_text,
        }
        if command in handlers:
            await self.send_message(chat_id, await handlers[command](args.strip()))
            return
        if command == "notify":
            await self.send_message(chat_id, await self._notify(args.strip()))
            return
        await self.send_message(chat_id, "این دستور رو نمی‌شناسم؛ /help رو بزن.")

    async def _status_text(self, _: str = "") -> str:
        async with self.database.session() as session:
            contracts = await session.scalar(
                select(func.count())
                .select_from(Contract)
                .where(Contract.is_active.is_(True), Contract.is_crypto.is_(True))
            )
            last_job = await session.scalar(select(JobRun).order_by(JobRun.started_at.desc()).limit(1))
        job_text = "ندارد"
        if last_job is not None:
            job_text = f"{last_job.job_name}: {last_job.status}"
        return (
            "اوضاع تایتان\n"
            f"قراردادهای کریپتو: {contracts or 0}\n"
            f"آخرین کار: {job_text}"
        )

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
            return "فعلاً سیگنال فعال استراتژی نیست."
        lines = ["سیگنال‌های استراتژی"]
        for signal, contract in rows:
            lines.append(
                f"{contract.symbol} [{signal.timeframe}] {signal.direction} "
                f"{signal.strategy_id} score={signal.signal_score} status={signal.status}"
            )
        return "\n".join(lines)

    async def _notify(self, args: str) -> str:
        parts = args.lower().split()
        if len(parts) != 2 or parts[0] != "trade":
            return "مثلاً بزن: /notify trade on"
        enabled = _parse_on_off(parts[1])
        if enabled is None:
            return "باید on یا off رو بزنی."
        category = "TRADE_SIGNALS"
        async with self.database.session() as session:
            rows = await get_notification_settings(session, self.settings)
            rows[category].enabled = enabled
            if enabled and not rows[category].chat_ids:
                rows[category].chat_ids = list(self.settings.telegram_chat_ids)
        return f"اعلان {category} {'روشن' if enabled else 'خاموش'} شد."


def _parse_on_off(value: str) -> bool | None:
    normalized = value.strip().lower()
    if normalized in {"on", "1", "true", "yes", "روشن"}:
        return True
    if normalized in {"off", "0", "false", "no", "خاموش"}:
        return False
    return None


__all__ = ["HELP_TEXT", "TELEGRAM_COMMANDS", "TelegramCommandBot", "split_message"]
