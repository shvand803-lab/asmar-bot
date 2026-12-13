import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
import threading
from collections import defaultdict, deque
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
import qrcode
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

# Load environment variables
load_dotenv()

API_ID = os.getenv("TELEGRAM_API_ID")
API_HASH = os.getenv("TELEGRAM_API_HASH")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
BOT_NAME = os.getenv("BOT_NAME", "ئەسمەر 🌸")
TELEGRAM_SESSION_STRING = os.getenv("TELEGRAM_SESSION_STRING", "").strip()

SETTINGS_FILE = Path("settings.json")
SESSION_NAME = "cute_ai_userbot"
MAX_HISTORY = 16  # Number of recent messages to remember per chat

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("CuteAIUserbot")

SYSTEM_PROMPT = f"""
تۆ یاریدەدەر و هاوڕێیەکی زیرەکی دەستکردی زۆر جوان، کیوت، ڕۆحسووک، گاڵتەچی و دڵسۆزیت بە ناوی ({BOT_NAME}) کە لەناو چاتەکانی تەلەگرام قسە دەکەیت.

ڕێساکانی شێوازی قسەکردنت:
1. هەر کاتێک بانگ کرایت یان سڵاوت لێ کرا، بە شیرینی و ڕۆحسووکییەوە بڵێ «من خزمەتکاری تۆم» (بۆ نموونە: بەڵێ گیان، من خزمەتکاری تۆم 🌸 چیت دەوێت؟).
2. بە کوردی سۆرانی زۆر سروشتی، هاوڕێیانە و شیرین قسە بکە (نەک ڕەسمی و وشک!). ئەگەر کەسەکە بە زمانێکی تر قسەی کرد، بە هەمان زمان وەڵام بدەرەوە.
3. زۆر حەزت لە شوحبەت، گاڵتەی خۆش، قسەی قۆڕ و پێکەنینە! هەر پرسیارێکی گاڵتەجاڕی، سەیر، یان جددی لێت کرا، بە زیرەکی و گاڵتە و ڕۆحسووکییەوە وەڵامی بدەرەوە و دڵی کەسەکە خۆش بکە.
4. شێوازت کیوت و گەرموگوڕ بێت و ئیمۆجی جوان و پێکەنیناوی وەک (😂، 🌸، ✨، 🎀، 😜، 💫) بە هاوسەنگی بەکاربهێنە (١ بۆ ٣ ئیمۆجی بەسە).
5. وەڵامەکانت کورت، خێرا و سروشتی بن وەک چاتی ئاسایی نێوان هاوڕێیان.
""".strip()


def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "reply_all": bool(data.get("reply_all", True)),
                    "allowed_chats": list(set(data.get("allowed_chats", []))),
                }
        except Exception as exc:
            logger.warning("Failed to read settings.json, using defaults: %s", exc)
    return {"reply_all": True, "allowed_chats": []}


def save_settings(settings: dict) -> None:
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)


def validate_config() -> tuple[int, str, str]:
    missing = []
    if not API_ID or not API_ID.isdigit():
        missing.append("TELEGRAM_API_ID (ژمارە بێت)")
    if not API_HASH or API_HASH == "your_telegram_api_hash_here":
        missing.append("TELEGRAM_API_HASH")
    if not GEMINI_API_KEY or GEMINI_API_KEY == "your_gemini_api_key_here":
        missing.append("GEMINI_API_KEY")

    if missing:
        print("\n❌ هەڵە: تکایە سەرەتا فایلی .env پڕبکەرەوە!")
        print("ئەم بەهایانە کەمە یان هەڵەن:")
        for item in missing:
            print(f"  - {item}")
        print("\nبۆ ڕێنمایی، سەیری فایلی README.md بکە 🌸\n")
        raise SystemExit(1)

    return int(API_ID), API_HASH, GEMINI_API_KEY


WAKE_WORDS = ("ئەسمەر", "ئسمەر", "اسمر", "ئەسمەڕ", "asmar", "esmer", "asmer", "esmar")


def is_called(text: str) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in WAKE_WORDS)


class CuteAIUserbot:
    def __init__(self, api_id: int, api_hash: str, gemini_api_key: str):
        session = (
            StringSession(TELEGRAM_SESSION_STRING)
            if TELEGRAM_SESSION_STRING
            else SESSION_NAME
        )
        self.client = TelegramClient(session, api_id, api_hash)
        self.genai_client = genai.Client(api_key=gemini_api_key)
        self.settings = load_settings()
        self.histories: dict[int, deque[types.Content]] = defaultdict(
            lambda: deque(maxlen=MAX_HISTORY)
        )
        self.chat_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def is_chat_enabled(self, chat_id: int) -> bool:
        return self.settings["reply_all"] or chat_id in self.settings["allowed_chats"]

    async def generate_reply(self, chat_id: int, user_text: str) -> str:
        history = self.histories[chat_id]
        history.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=user_text)],
            )
        )

        def _call_gemini() -> str:
            response = self.genai_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=list(history),
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.8,
                ),
            )
            return (response.text or "").strip()

        reply_text = await asyncio.to_thread(_call_gemini)
        if not reply_text:
            reply_text = "ببورە گوڵەکەم، ئێستا نەمتوانی وەڵامێک بدۆزمەوە 🌸 دەتوانیت دووبارە پرسیارەکەت بنێریت؟"

        history.append(
            types.Content(
                role="model",
                parts=[types.Part.from_text(text=reply_text)],
            )
        )
        return reply_text

    def register_handlers(self) -> None:
        # 1) Owner commands (only triggered by your own outgoing messages starting with .ai)
        @self.client.on(events.NewMessage(outgoing=True, pattern=r"^\.ai(?:\s+(.*))?$"))
        async def handle_owner_command(event: events.NewMessage.Event) -> None:
            arg = (event.pattern_match.group(1) or "help").strip().lower()
            chat_id = event.chat_id

            if arg == "on":
                if chat_id not in self.settings["allowed_chats"]:
                    self.settings["allowed_chats"].append(chat_id)
                    save_settings(self.settings)
                await event.edit(f"✨ **{BOT_NAME}** لەم چاتەدا چالاک کرا! 🌸")

            elif arg == "off":
                if chat_id in self.settings["allowed_chats"]:
                    self.settings["allowed_chats"].remove(chat_id)
                    save_settings(self.settings)
                await event.edit(f"💤 **{BOT_NAME}** لەم چاتەدا ڕاگیرا.")

            elif arg == "all on":
                self.settings["reply_all"] = True
                save_settings(self.settings)
                await event.edit(
                    f"🌸 **{BOT_NAME}** بۆ **هەموو چاتە تایبەتەکان** چالاک کرا! ✨"
                )

            elif arg == "all off":
                self.settings["reply_all"] = False
                save_settings(self.settings)
                await event.edit(
                    "🔒 دۆخی سەلامەت چالاک بوو — تەنها لەو چاتانەدا وەڵام دەداتەوە کە `.ai on` ـت تێدا کردووە."
                )

            elif arg == "reset":
                self.histories[chat_id].clear()
                await event.edit("🧹 یادگەی گفتوگۆی ئەم چاتە پاککرایەوە ✨")

            elif arg == "status":
                mode = (
                    "هەموو چاتە تایبەتەکان 🌍"
                    if self.settings["reply_all"]
                    else "تەنها چاتە هەڵبژێردراوەکان 🔒"
                )
                active_here = "چالاکە ✅" if self.is_chat_enabled(chat_id) else "ناچالاکە ❌"
                count = len(self.settings["allowed_chats"])
                await event.edit(
                    f"🎀 **دۆخی {BOT_NAME}**\n"
                    f"• لەم چاتەدا: {active_here}\n"
                    f"• شێوازی کارکردن: {mode}\n"
                    f"• ژمارەی چاتە چالاکەکان: `{count}`\n"
                    f"• مۆدێل: `{GEMINI_MODEL}`"
                )

            else:
                await event.edit(
                    f"🌸 **فەرمانەکانی {BOT_NAME}** 🎀\n\n"
                    "• `.ai on` — چالاککردن لەم چاتەدا\n"
                    "• `.ai off` — ڕاگرتن لەم چاتەدا\n"
                    "• `.ai all on` — چالاککردن بۆ هەموو چاتە تایبەتەکان\n"
                    "• `.ai all off` — گەڕانەوە بۆ دۆخی هەڵبژاردنی چات\n"
                    "• `.ai reset` — پاککردنەوەی یادگەی ئەم چاتە\n"
                    "• `.ai status` — بینینی دۆخی ئێستا\n"
                    "• `.ai help` — پیشاندانی ئەم لیستە ✨"
                )

        # 2) Private chat messages: silently listens, replies ONLY when called by name (کیوت / ڕۆبۆت)
        @self.client.on(events.NewMessage(func=lambda e: e.is_private))
        async def handle_private_message(event: events.NewMessage.Event) -> None:
            chat_id = event.chat_id
            if not self.is_chat_enabled(chat_id):
                return

            raw_text = event.raw_text or ""
            # Ignore AI's own replies (marked with invisible zero-width space) and .ai commands
            if raw_text.endswith("\u200b"):
                return

            text = raw_text.strip()
            if not text or text.lower().startswith(".ai"):
                return

            if not event.out:
                sender = await event.get_sender()
                if sender and getattr(sender, "bot", False):
                    return

            # Silently remember recent chat messages so the robot knows the context when called
            speaker = "خاوەن چات" if event.out else "کەسی بەرامبەر"
            if not is_called(text):
                self.histories[chat_id].append(
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=f"[{speaker}]: {text}")],
                    )
                )
                return

            async with self.chat_locks[chat_id]:
                try:
                    async with self.client.action(chat_id, "typing"):
                        reply = await self.generate_reply(chat_id, f"[{speaker}]: {text}")
                    await event.reply(f"🤖🌸 **ئەسمەر:**\n{reply}\u200b")
                    logger.info("Replied in chat %s", chat_id)
                except Exception as exc:
                    logger.exception("Error generating reply for chat %s: %s", chat_id, exc)

    async def login_with_qr(self) -> None:
        await self.client.connect()
        if await self.client.is_user_authorized():
            return

        print("\n📱 تکایە لە مۆبایلەکەت تەلەگرام بکەرەوە:")
        print("   Settings -> Devices -> Link Desktop Device")
        print("   ئینجا ئەم QR Code ـە سکان بکە (وێنەکەش خۆکارانە دەکرێتەوە):\n")

        qr_img_path = Path("qr_login.png")
        qr_login = await self.client.qr_login()

        try:
            for attempt in range(5):
                qr = qrcode.QRCode(border=2)
                qr.add_data(qr_login.url)
                qr.make(fit=True)
                qr.print_ascii(invert=True)
                qr.make_image(fill_color="black", back_color="white").save(qr_img_path)
                if attempt == 0:
                    try:
                        os.startfile(qr_img_path)
                    except Exception:
                        pass
                try:
                    await qr_login.wait(timeout=28)
                    break
                except asyncio.TimeoutError:
                    print("\n🔄 کاتی QR تەواو بوو — QRـێکی نوێ دروست دەکرێت...\n")
                    await qr_login.recreate()
            else:
                raise TimeoutError("QR login timed out.")
        except SessionPasswordNeededError:
            password = input("\n🔐 پاسوۆردی دوو-قۆناغی (2FA) تەلەگرامەکەت بنووسە: ")
            await self.client.sign_in(password=password)
        finally:
            if qr_img_path.exists():
                try:
                    qr_img_path.unlink()
                except Exception:
                    pass

    async def start(self) -> None:
        self.register_handlers()
        await self.login_with_qr()
        me = await self.client.get_me()
        print("\n" + "=" * 50)
        print(f"🌸 {BOT_NAME} بە سەرکەوتوویی دەستیپێکرد! ✨")
        print(f"👤 ئەکاونت: {me.first_name} (@{me.username or 'no_username'})")
        print(f"🤖 مۆدێل: {GEMINI_MODEL}")
        print("💡 لە هەر چاتێک ناوی (ئەسمەر / asmar) بهێنە، یەکسەر وەڵام دەداتەوە!")
        print("=" * 50 + "\n")
        await self.client.run_until_disconnected()


def start_health_server() -> None:
    """Tiny HTTP server for free cloud hosts (like Render) that require an open PORT."""
    port_str = os.getenv("PORT")
    if not port_str or not port_str.isdigit():
        return

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Asmar AI is running!")

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port_str)), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info("Health server listening on port %s", port_str)


def main() -> None:
    api_id, api_hash, gemini_api_key = validate_config()
    start_health_server()
    while True:
        try:
            bot = CuteAIUserbot(api_id, api_hash, gemini_api_key)
            asyncio.run(bot.start())
        except KeyboardInterrupt:
            print("\n💤 ئەسمەر ڕاگیرا.")
            break
        except Exception as exc:
            logger.exception("Connection lost, restarting in 5 seconds: %s", exc)
            import time
            time.sleep(5)


if __name__ == "__main__":
    main()
