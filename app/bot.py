"""Telegram-bot (LLTD 9). Oddiy matn, parse_mode ishlatilmaydi."""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

RETRY_DELAYS = (2, 5, 15)
POLL_DELAYS = (5, 15, 60)  # polling yiqilsa qayta urinish oralig'i (oxirgisi takrorlanadi)
ROLES = ("staff", "manager", "owner")  # ofitsiantlar guruhi, menejer, ega
# bosqichsiz hodisalar kimga boradi
KIND_ROLES = {"wait": ["manager"], "queue": ["manager"], "left": ["manager", "owner"],
              "no_receipt": ["owner"], "low_stock": ["manager"], "uniform": ["manager"]}


def fmt_duration(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    if m:
        return f"{m} daqiqa {s:02d} soniya"
    return f"{s} soniya"


def _local_hm(iso: str | None = None) -> str:
    if iso:
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone().strftime("%H:%M")
        except ValueError:
            pass
    return datetime.now().astimezone().strftime("%H:%M")


def _caption(event: dict) -> str:
    hm = _local_hm(event.get("created_at"))
    if event.get("kind") == "queue":
        return (f"{event['zone_name']}: navbat yig'ildi\n"
                f"{event.get('people', 0)} kishi {fmt_duration(event['value_sec'])}dan beri turibdi.\n"
                f"{hm}")
    if event.get("kind") == "left":
        text = (f"{event['zone_name']}: mehmon ketib qoldi\n"
                f"{fmt_duration(event['value_sec'])} kutdi, xodim kelmadi.\n{hm}")
        return text + ("\nDemo rejim" if event.get("demo") else "")
    if event.get("kind") == "no_receipt":
        text = f"{event['zone_name']}: mehmon ketdi, chek yo'q\n{event.get('note') or ''}\n{hm}"
        return text + ("\nDemo rejim" if event.get("demo") else "")
    if event.get("kind") == "low_stock":
        return f"Ombor: kam qoldi\n{event.get('note') or ''}\n{hm}"
    if event.get("kind") == "uniform":
        v = event.get("vlm") or {}
        text = f"{event['zone_name']}: {event.get('note') or ''}\n"
        text += f"AI {v['seen']} kadrdan {v['no']} tasida shuni ko'rdi.\n{hm}" if v else hm
        return text + ("\nDemo rejim" if event.get("demo") else "")
    tail = "AI tekshirdi" if event.get("vlm") is not None else "AI tekshirmagan"
    text = (f"{event['zone_name']}: mehmon kutyapti\n"
            f"{fmt_duration(event['value_sec'])}dan beri xodim kelmadi.\n"
            f"{hm} · {tail}")
    if event.get("demo"):
        text += "\nDemo rejim"
    return text


def _fmt_or_none(v: float | None) -> str:
    return fmt_duration(v) if v is not None else "ma'lumot yo'q"


class Notifier:
    def __init__(self, token: str,
                 get_chats: Callable[[], dict[str, list[int]]],
                 on_feedback: Callable[[int, str, str], Awaitable[dict | None]],
                 get_stats: Callable[[], Awaitable[dict]]):
        self.token = token or ""
        self.get_chats = get_chats
        self.on_feedback = on_feedback
        self.get_stats = get_stats
        self.bot: Bot | None = None
        self.dp: Dispatcher | None = None
        self._task: asyncio.Task | None = None
        self._stopped: asyncio.Event | None = None  # stop() chaqirilganini bildiradi

    @property
    def enabled(self) -> bool:
        return bool(self.token.strip())

    def _chats(self, roles) -> list[int]:
        """Rollar bo'yicha chatlar, takrorsiz. Menejer yoki ega kiritilmagan bo'lsa, biri ikkinchisining xabarini oladi."""
        try:
            chats = self.get_chats()
        except Exception:
            logging.exception("chat ro'yxatini olib bo'lmadi")
            return []
        out: list[int] = []
        for r in roles:
            ids = chats.get(r) or chats.get({"manager": "owner", "owner": "manager"}.get(r, ""), [])
            out += [i for i in ids if i not in out]
        return out

    def _allowed(self) -> list[int]:
        return self._chats(ROLES)

    async def start(self):
        if not self.enabled or self._task is not None:
            return
        self.bot = Bot(self.token)
        self.dp = Dispatcher()
        self._stopped = asyncio.Event()
        self.dp.message.register(self._cmd_start, Command("start"))
        self.dp.message.register(self._cmd_today, Command("bugun"))
        self.dp.callback_query.register(self._on_callback, F.data.startswith("fb:"))
        self._task = asyncio.create_task(self._poll())

    async def _poll(self):
        """Polling xato bilan tugasa, `stop()` chaqirilmaguncha POLL_DELAYS oralig'ida qayta ishga tushadi."""
        fails = 0
        while not self._stopped.is_set():
            try:
                await self.dp.start_polling(self.bot, handle_signals=False)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Telegram polling to'xtadi")
            delay = POLL_DELAYS[min(fails, len(POLL_DELAYS) - 1)]
            fails += 1
            logging.warning("Telegram polling %s soniyadan keyin qayta ishga tushadi", delay)
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        if self._stopped is not None:
            self._stopped.set()
        if self.dp is not None:
            try:
                await self.dp.stop_polling()
            except Exception:
                pass
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                self._task.cancel()
            self._task = None
        if self.bot is not None:
            try:
                await self.bot.session.close()
            except Exception:
                pass
            self.bot = None
        self.dp = None

    async def _retry(self, chat_id: int, make):
        for i in range(len(RETRY_DELAYS) + 1):
            try:
                return await make()
            except Exception as e:
                if i < len(RETRY_DELAYS):
                    logging.warning("Telegram yuborish xatosi (chat %s): %r, qayta uriniladi", chat_id, e)
                    await asyncio.sleep(RETRY_DELAYS[i])
                else:
                    logging.error("Telegram yuborib bo'lmadi (chat %s): %r", chat_id, e)
        return None

    async def send_event(self, event: dict, clip_path: str | None,
                         snapshot_path: str | None, roles: list[str] | None = None) -> list[tuple[int, int]]:
        if not self.enabled or self.bot is None:
            return []
        caption = _caption(event)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Tasdiqlash", callback_data=f"fb:{event['id']}:ok"),
            InlineKeyboardButton(text="Noto'g'ri signal", callback_data=f"fb:{event['id']}:no"),
        ]])
        results: list[tuple[int, int]] = []
        for chat_id in self._chats(roles or KIND_ROLES.get(event.get("kind"), ROLES[1:])):
            def make(chat_id=chat_id):
                if clip_path:
                    return self.bot.send_video(chat_id, FSInputFile(clip_path), caption=caption,
                                               supports_streaming=True, reply_markup=kb)
                if snapshot_path:
                    return self.bot.send_photo(chat_id, FSInputFile(snapshot_path),
                                               caption=caption, reply_markup=kb)
                return self.bot.send_message(chat_id, caption, reply_markup=kb)
            msg = await self._retry(chat_id, make)
            if msg is not None:
                results.append((chat_id, msg.message_id))
        return results

    async def send_notice(self, zone_name: str, wait_sec: float, roles: list[str], demo: bool) -> list[tuple[int, int]]:
        """1-bosqich: klipsiz, tugmasiz qisqa xabar."""
        if not self.enabled or self.bot is None:
            return []
        text = f"{zone_name}: mehmon {fmt_duration(wait_sec)}dan beri kutyapti. Iltimos, yondashing."
        if demo:
            text += "\nDemo rejim"
        out = []
        for chat_id in self._chats(roles):
            msg = await self._retry(chat_id, lambda c=chat_id: self.bot.send_message(c, text))
            if msg is not None:
                out.append((chat_id, msg.message_id))
        return out

    async def send_reminder(self, event: dict, wait_sec: float, roles: list[str], targets: list[tuple[int, int]]):
        if not self.enabled or self.bot is None:
            return
        text = f"Eslatma. {event['zone_name']}: mehmon hali ham kutyapti, {fmt_duration(wait_sec)} bo'ldi."
        first: dict[int, int] = {}
        for chat_id, message_id in targets:
            first.setdefault(chat_id, message_id)
        for chat_id in self._chats(roles):
            await self._retry(chat_id, lambda c=chat_id: self.bot.send_message(c, text, reply_to_message_id=first.get(c)))

    async def send_resolved(self, event: dict, targets: list[tuple[int, int]]):
        if not self.enabled or self.bot is None:
            return
        if event.get("kind") == "queue":
            text = f"Navbat tarqaldi. {fmt_duration(event.get('response_sec') or event.get('value_sec') or 0)} davom etdi."
        else:
            if event.get("response_sec") is None:
                return
            text = f"Xodim {fmt_duration(event['response_sec'])}da keldi."
        for chat_id, message_id in targets:
            await self._retry(chat_id, lambda c=chat_id, m=message_id:
                              self.bot.send_message(c, text, reply_to_message_id=m))

    async def send_text(self, text: str):
        if not self.enabled or self.bot is None:
            return
        for chat_id in self._chats(["owner"]):
            await self._retry(chat_id, lambda c=chat_id: self.bot.send_message(c, text))

    async def _cmd_start(self, message: Message):
        await message.answer(
            f"Camora boti. Chat raqamingiz: {message.chat.id}. "
            "Shu raqamni Camora'ni o'rnatgan odamga yuboring: u sizni ro'yxatga qo'shadi.")

    async def _cmd_today(self, message: Message):
        if message.chat.id not in self._allowed():
            return
        s = await self.get_stats()
        acc = s.get("accuracy")
        acc_txt = f"{round(acc * 100)} %" if acc is not None else "ma'lumot yo'q"
        await message.answer(
            f"Bugun: {s.get('alerts', 0)} ta signal, "
            f"ketib qolgan mehmonlar {s.get('left', 0)} ta, "
            f"o'rtacha kutish {_fmt_or_none(s.get('avg_wait_sec'))}, "
            f"eng uzoq kutish {_fmt_or_none(s.get('max_wait_sec'))}, "
            f"navbatlar {s.get('queues', 0)} ta, "
            f"signal aniqligi {acc_txt}")

    async def _on_callback(self, callback: CallbackQuery):
        msg = callback.message
        if msg is None:
            await callback.answer()
            return
        if msg.chat.id not in self._allowed():
            await callback.answer("Bu chat Camora'ga ulanmagan", show_alert=True)
            return
        try:
            _, ev_id, act = callback.data.split(":")
            event_id = int(ev_id)
        except ValueError:
            return
        if act not in ("ok", "no"):
            return
        name = callback.from_user.full_name
        updated = await self.on_feedback(event_id, "confirmed" if act == "ok" else "false", name)
        if updated is None:
            await callback.answer("Bu signal allaqachon belgilangan")
            return
        label = "Tasdiqlandi" if act == "ok" else "Noto'g'ri signal"
        suffix = f"\n{label}: {name}, {_local_hm()}"
        try:
            await msg.edit_reply_markup(reply_markup=None)
            if msg.caption is not None:
                await msg.edit_caption(caption=msg.caption + suffix)
            else:
                await msg.edit_text((msg.text or "") + suffix)
        except Exception as e:
            logging.warning("Xabarni tahrirlab bo'lmadi: %r", e)
        await callback.answer("Saqlandi")
