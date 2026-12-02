import os
import re
import io
import json
import html
import time
import random
import shutil
import asyncio
import urllib.parse
from collections import defaultdict, deque

import aiohttp
import edge_tts
from aiohttp import web
from dotenv import load_dotenv
from PIL import Image
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (
    FloodWaitError, RPCError, ApiIdInvalidError,
    ChatWriteForbiddenError, UserBannedInChannelError, SlowModeWaitError,
)
from telethon.tl.types import InputStickerSetShortName
from telethon.tl.functions.messages import GetStickerSetRequest

try:
    from google import genai
    from google.genai import types as genai_types
except Exception:  # gemini optional
    genai = None
    genai_types = None

load_dotenv()

# ===================== CONFIG (sab kuch .env / host ke env vars se) =====================
API_ID = int(os.getenv("TG_API_ID", "0") or 0)
API_HASH = os.getenv("TG_API_HASH", "")
PHONE = os.getenv("TG_PHONE", "")
SESSION_STRING = os.getenv("SESSION_STRING", "")      # hosting ke liye (gen_session.py se banao)
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "")

# Extra naam jin pe bot reply karega (comma separated). Username/first name auto add hote hain.
BOT_NAMES = [n.strip().lower() for n in os.getenv("BOT_NAMES", "siku").split(",") if n.strip()]
# Sticker packs ke short names (comma separated). Khali chhodo to sirf chat me mile stickers use honge.
STICKER_PACKS = [p.strip() for p in os.getenv("STICKER_PACKS", "").split(",") if p.strip()]

PORT = int(os.getenv("PORT", "0") or 0)               # host ko keep-alive/health endpoint chahiye to
SESSION_NAME = "my_userbot"

if not API_ID or not API_HASH:
    print("❌ TG_API_ID and TG_API_HASH required (.env me daalo)")
    raise SystemExit(1)

# ===== Human-like / safety settings =====
USER_COOLDOWN = 6            # same user ko itne sec me dobara reply nahi (group)
CHAT_COOLDOWN = 3            # same chat me do replies ke beech minimum gap
MAX_REPLIES_PER_MIN = 12     # poore account ka global limit (restriction se bachne ke liye)
TAG_DELAY = (2.0, 4.0)       # tagall me har tag ke beech random delay
TAG_LIMIT = int(os.getenv("TAG_LIMIT", "200"))
STICKER_CHANCE = 0.12        # reply ke baad sticker bhejne ka chance
STICKER_GAP = 600            # same chat me do stickers ke beech min seconds
HISTORY_LEN = 14

# ===================== STATE =====================
STATE_FILE = "bot_state.json"
SUDO_FILE = "sudo_users.json"


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠️ Save error {path}: {e}")


state = load_json(STATE_FILE, {"ai_enabled": True})
sudo_users = set(load_json(SUDO_FILE, []))


def save_state():
    save_json(STATE_FILE, state)


def save_sudo():
    save_json(SUDO_FILE, list(sudo_users))


# ===================== AI CLIENTS =====================
gemini_client = None
if GEMINI_API_KEY and genai:
    try:
        gemini_client = genai.Client(api_key=GEMINI_API_KEY)
        print("✅ Gemini ready")
    except Exception as e:
        print(f"⚠️ Gemini init failed: {e}")

for _n, _k in (("Groq", GROQ_API_KEY), ("Mistral", MISTRAL_API_KEY),
               ("OpenRouter", OPENROUTER_API_KEY), ("Pollinations", POLLINATIONS_API_KEY)):
    if _k:
        print(f"✅ {_n} key loaded")

# ===================== PERSONA =====================
SYSTEM_PROMPT = (
    "Tum ek normal dost jaise Telegram pe chat karte ho. Naam: Siku. "
    "Hinglish (Roman Hindi + English mix) me baat karo, jis language me samne wala likhe usi me reply do. "
    "Reply chhota rakho (1-2 line, max 3), casual tone, kabhi kabhi ek emoji, lowercase chalega. "
    "Markdown, bullet points, headings ya lambe lecture mat do. "
    "'As an AI' jaisi lines mat bolo. Har baar sawal wapas mat poochho. "
    "Agar koi seriously poochhe ki tum bot/AI ho ya nahi, to jhooth mat bolo. "
    "Gaali, adult ya harmful cheezon me help mat karo, politely mana kar do."
)

# ===================== SAFETY: NSFW =====================
NSFW_WORDS = {
    "nude", "naked", "nsfw", "porn", "porno", "pornography", "sex", "sexual", "sexting",
    "xxx", "erotic", "hentai", "onlyfans", "escort", "topless", "explicit", "nipple",
    "nipples", "genital", "genitals", "penis", "vagina", "breast", "breasts", "boob",
    "boobs", "loli", "shota", "incest", "rape", "bdsm", "fetish", "orgasm",
    "masturbation", "blowjob", "cum", "semen", "anal", "dick", "cock", "pussy",
    "cumshot", "strip", "stripping",
}


def is_safe_prompt(prompt: str) -> bool:
    if not prompt or len(prompt.strip()) < 2:
        return False
    low = prompt.lower()
    if any(w in NSFW_WORDS for w in re.findall(r"\w+", low)):
        return False
    return not any(p in low for p in ("child porn", "underage", "minor nude"))


# ===================== AI CHAT =====================
chat_history = defaultdict(lambda: deque(maxlen=HISTORY_LEN))  # chat_id -> (speaker, text)


def clean_reply(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^(siku|assistant|bot)\s*[:\-]\s*", "", text, flags=re.I)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    return text.strip().strip('"').strip()


async def _gemini_reply(transcript: str) -> str:
    if not gemini_client:
        return ""
    try:
        resp = await asyncio.to_thread(
            gemini_client.models.generate_content,
            model="gemini-2.5-flash",
            contents=transcript,
            config=genai_types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT, max_output_tokens=300, temperature=0.9,
            ),
        )
        return (resp.text or "").strip()
    except Exception as e:
        print(f"⚠️ Gemini error: {e}")
        return ""


async def _openai_compat(name, url, key, model, messages, extra_headers=None) -> str:
    if not key:
        return ""
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                url, headers=headers,
                json={"model": model, "messages": messages, "max_tokens": 300, "temperature": 0.9},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                if r.status != 200:
                    print(f"⚠️ {name} HTTP {r.status}: {(await r.text())[:150]}")
                    return ""
                data = await r.json()
                return (data["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        print(f"⚠️ {name} error: {e}")
        return ""


async def get_ai_reply(chat_id: int, speaker: str, text: str) -> str:
    hist = chat_history[chat_id]
    hist.append((speaker, text))

    transcript = "\n".join(f"{who}: {msg}" for who, msg in hist) + "\nSiku:"
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for who, msg in hist:
        if who == "Siku":
            messages.append({"role": "assistant", "content": msg})
        else:
            messages.append({"role": "user", "content": f"{who}: {msg}"})

    providers = (
        lambda: _gemini_reply(transcript),
        lambda: _openai_compat("Groq", "https://api.groq.com/openai/v1/chat/completions",
                               GROQ_API_KEY, "llama-3.3-70b-versatile", messages),
        lambda: _openai_compat("Mistral", "https://api.mistral.ai/v1/chat/completions",
                               MISTRAL_API_KEY, "mistral-small-latest", messages),
        lambda: _openai_compat("OpenRouter", "https://openrouter.ai/api/v1/chat/completions",
                               OPENROUTER_API_KEY, "meta-llama/llama-3.1-8b-instruct:free", messages,
                               {"HTTP-Referer": "https://telegram.org", "X-Title": "Userbot"}),
    )
    for fn in providers:
        out = clean_reply(await fn())
        if out:
            hist.append(("Siku", out))
            return out

    return ""  # sab providers fail => chup raho (error message spam nahi)


# ===================== IMAGE GENERATION =====================
async def _pollinations_image(prompt: str):
    if not POLLINATIONS_API_KEY:
        return None, "no_key"
    safe = "safe for work, family friendly, no nudity, no violence, " + prompt.strip()
    url = "https://gen.pollinations.ai/image/" + urllib.parse.quote(safe)
    params = {"model": "flux", "width": 1024, "height": 1024, "safe": "true", "nologo": "true"}
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}", "Accept": "image/*"}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, params=params, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=120)) as r:
                if r.status == 200:
                    data = await r.read()
                    if data and len(data) > 5000:
                        return data, "ok"
                    return None, "small"
                print(f"⚠️ Pollinations HTTP {r.status}")
                return None, f"http_{r.status}"
    except Exception as e:
        print(f"⚠️ Pollinations error: {e}")
        return None, "exception"


async def _gemini_image(prompt: str):
    if not gemini_client:
        return None, "no_client"
    safe = "safe for work, family friendly, no nudity, no violence, " + prompt.strip()
    try:
        resp = await asyncio.to_thread(
            gemini_client.models.generate_content,
            model="gemini-2.5-flash-image",
            contents=safe,
            config=genai_types.GenerateContentConfig(response_modalities=["IMAGE"]),
        )
        if resp.candidates and resp.candidates[0].content.parts:
            for part in resp.candidates[0].content.parts:
                if part.inline_data:
                    return part.inline_data.data, "ok"
        return None, "no_image"
    except Exception as e:
        print(f"⚠️ Gemini image error: {e}")
        return None, "exception"


def to_jpeg(data: bytes) -> bytes:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


async def generate_image(prompt: str):
    if not is_safe_prompt(prompt):
        return None, "blocked"
    for fn in (_pollinations_image, _gemini_image):
        data, status = await fn(prompt)
        if data:
            try:
                return await asyncio.to_thread(to_jpeg, data), "ok"
            except Exception as e:
                print(f"⚠️ Image decode error: {e}")
    return None, "all_failed"


# ===================== VOICE (TTS) =====================
async def text_to_voice(client, text: str, chat_id: int, reply_to=None):
    text = (text or "").strip()[:800]
    if not text:
        return False
    ts = int(time.time() * 1000)
    mp3, ogg = f"voice_{chat_id}_{ts}.mp3", f"voice_{chat_id}_{ts}.ogg"
    try:
        await edge_tts.Communicate(text, "en-IN-NeerjaNeural").save(mp3)
        path = mp3
        if shutil.which("ffmpeg"):
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", mp3, "-c:a", "libopus", "-b:a", "48k", ogg,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
            if os.path.exists(ogg) and os.path.getsize(ogg) > 0:
                path = ogg
        await client.send_file(chat_id, path, voice_note=True, reply_to=reply_to)
        return True
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds + 1)
        return False
    except Exception as e:
        print(f"⚠️ Voice error: {e}")
        return False
    finally:
        for p in (mp3, ogg):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


# ===================== STICKERS (bot khud use karta hai, command nahi) =====================
sticker_pool = []            # Document objects (packs + chat me mile stickers)
last_sticker_time = defaultdict(float)


async def load_sticker_packs(client):
    for pack in STICKER_PACKS:
        try:
            res = await client(GetStickerSetRequest(
                stickerset=InputStickerSetShortName(short_name=pack), hash=0))
            sticker_pool.extend(res.documents)
            print(f"✅ Sticker pack loaded: {pack} ({len(res.documents)})")
        except Exception as e:
            print(f"⚠️ Sticker pack '{pack}' load failed: {e}")


def learn_sticker(doc):
    if doc and all(getattr(d, "id", None) != doc.id for d in sticker_pool):
        sticker_pool.append(doc)
        if len(sticker_pool) > 300:
            sticker_pool.pop(random.randrange(len(sticker_pool)))


async def maybe_send_sticker(client, chat_id, force=False):
    if not sticker_pool:
        return
    now = time.time()
    if not force and now - last_sticker_time[chat_id] < STICKER_GAP:
        return
    try:
        await asyncio.sleep(random.uniform(0.8, 2.0))
        await client.send_file(chat_id, random.choice(sticker_pool))
        last_sticker_time[chat_id] = now
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds + 1)
    except Exception as e:
        print(f"⚠️ Sticker send error: {e}")


# ===================== HELPERS =====================
client = (TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH,
                         connection_retries=None, retry_delay=5, auto_reconnect=True)
          if SESSION_STRING else
          TelegramClient(SESSION_NAME, API_ID, API_HASH,
                         connection_retries=None, retry_delay=5, auto_reconnect=True))

me = None
bot_names = set(BOT_NAMES)
reply_times = deque(maxlen=MAX_REPLIES_PER_MIN)
last_chat_reply = defaultdict(float)
last_user_reply = defaultdict(float)
chat_locks = defaultdict(asyncio.Lock)
tag_tasks = {}   # chat_id -> asyncio.Task

CMD_RE = re.compile(r"^/siku(\w+)(?:@\w+)?(?:\s+(.*))?$", re.S | re.I)


def global_rate_ok() -> bool:
    now = time.time()
    while reply_times and now - reply_times[0] > 60:
        reply_times.popleft()
    return len(reply_times) < MAX_REPLIES_PER_MIN


async def get_target_user(event, arg):
    if event.is_reply:
        r = await event.get_reply_message()
        if r and r.sender_id:
            return r.sender_id
    arg = (arg or "").strip().split()[0] if arg and arg.strip() else ""
    if not arg:
        return None
    if arg.lstrip("-").isdigit():
        return int(arg)
    try:
        return (await client.get_entity(arg.lstrip("@"))).id
    except Exception:
        return None


async def is_addressed(event, text_lower: str) -> bool:
    """Private me hamesha (unhone chat shuru ki). Group me sirf tag / reply / naam lene pe."""
    if event.is_private:
        return True
    if event.mentioned:
        return True
    if event.is_reply:
        try:
            r = await event.get_reply_message()
            if r and r.sender_id == me.id:
                return True
        except Exception:
            pass
    for n in bot_names:
        if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text_lower):
            return True
    return False


def human_delay(reply: str) -> float:
    return min(0.8 + len(reply) * 0.04 + random.uniform(0.3, 1.2), 7.0)


async def send_human(event, reply: str):
    """Typing dikhao, thoda ruko, kabhi kabhi 2 messages me bhejo."""
    chat_id = event.chat_id
    parts = [p.strip() for p in re.split(r"\n{2,}", reply) if p.strip()][:2] or [reply]
    for i, part in enumerate(parts):
        async with client.action(chat_id, "typing"):
            await asyncio.sleep(human_delay(part))
        if i == 0 and not event.is_private:
            await event.reply(part)
        else:
            await client.send_message(chat_id, part)


# ===================== TAG ALL (one by one) =====================
async def tag_all_members(event, msg):
    chat_id = event.chat_id
    try:
        participants = await client.get_participants(chat_id, limit=TAG_LIMIT + 50)
    except Exception as e:
        await event.reply(f"❌ Members fetch nahi hue: {e}")
        return

    members = [u for u in participants
               if not u.bot and not u.deleted and u.id != me.id][:TAG_LIMIT]
    if not members:
        await event.reply("❌ Tag karne layak koi member nahi")
        return

    await event.reply(f"📣 {len(members)} members ko ek-ek karke tag kar raha hu... (/sikustoptag se rok sakte ho)")
    count = failed = 0
    for user in members:
        try:
            name = html.escape(user.first_name or user.username or "User")
            text = f'<a href="tg://user?id={user.id}">{name}</a>'
            if msg:
                text += " " + html.escape(msg)
            await client.send_message(chat_id, text, parse_mode="html")
            count += 1
            await asyncio.sleep(random.uniform(*TAG_DELAY))
        except FloodWaitError as e:
            print(f"⏳ Tag FloodWait {e.seconds}s")
            await asyncio.sleep(e.seconds + 2)
        except SlowModeWaitError as e:
            await asyncio.sleep(e.seconds + 1)
        except (ChatWriteForbiddenError, UserBannedInChannelError):
            await event.reply("❌ Is group me message bhejne ki permission nahi hai")
            return
        except asyncio.CancelledError:
            await client.send_message(chat_id, f"🛑 Tagging stop ({count} tagged)")
            raise
        except Exception as e:
            failed += 1
            print(f"⚠️ Tag error {user.id}: {e}")

    await client.send_message(chat_id, f"✅ {count} members tag kiye" + (f" ({failed} fail)" if failed else ""))


# ===================== COMMAND HANDLER =====================
HELP_TEXT = (
    "📋 **Siku Commands**\n\n"
    "**Owner:**\n"
    "`/sikuon` `/sikuoff` — AI chat on/off\n"
    "`/sikuaddsudo <id|reply>` — sudo add\n"
    "`/sikurmsudo <id|reply>` — sudo remove\n"
    "`/sikustop` — userbot band\n\n"
    "**Owner + Sudo:**\n"
    "`/sikutagall` — sab ko tag\n"
    "`/sikuall <msg>` — msg ke saath tag\n"
    "`/sikustoptag` — tagging roko\n"
    "`/sikuimg <prompt>` — safe image\n"
    "`/sikuvoice <text>` — voice note\n\n"
    "**Baaki sab:** mujhe tag/reply/naam lo to main baat karunga 🙂"
)


async def handle_command(event, cmd: str, arg: str, is_owner: bool, is_sudo: bool):
    chat_id = event.chat_id
    allowed = is_owner or is_sudo
    arg = (arg or "").strip()

    if cmd in ("help", "start"):
        await event.reply(HELP_TEXT, parse_mode="md")
    elif cmd == "on" and is_owner:
        state["ai_enabled"] = True; save_state()
        await event.reply("✅ AI chat **ON**", parse_mode="md")
    elif cmd == "off" and is_owner:
        state["ai_enabled"] = False; save_state()
        await event.reply("🛑 AI chat **OFF**", parse_mode="md")
    elif cmd == "addsudo" and is_owner:
        target = await get_target_user(event, arg)
        if not target:
            await event.reply("❌ Reply karo ya `/sikuaddsudo <id>` do", parse_mode="md")
        elif target == OWNER_ID or target == me.id:
            await event.reply("ℹ️ Owner ke paas already sab permission hai")
        else:
            sudo_users.add(target); save_sudo()
            await event.reply(f"✅ `{target}` ab sudo hai", parse_mode="md")
    elif cmd == "rmsudo" and is_owner:
        target = await get_target_user(event, arg)
        if target in sudo_users:
            sudo_users.discard(target); save_sudo()
            await event.reply(f"🗑️ `{target}` sudo se hata diya", parse_mode="md")
        else:
            await event.reply("⚠️ Ye sudo user nahi hai")
    elif cmd == "stop" and is_owner:
        await event.reply("🛑 Userbot band ho raha hai...")
        await client.disconnect()
    elif cmd in ("tagall", "all") and allowed:
        if not event.is_group:
            await event.reply("❌ Sirf groups me")
            return
        if cmd == "all" and not arg:
            await event.reply("❌ Usage: `/sikuall <message>`", parse_mode="md")
            return
        if chat_id in tag_tasks and not tag_tasks[chat_id].done():
            await event.reply("⚠️ Tagging already chal rahi hai")
            return
        task = asyncio.create_task(tag_all_members(event, arg or None))
        tag_tasks[chat_id] = task
    elif cmd == "stoptag" and allowed:
        t = tag_tasks.get(chat_id)
        if t and not t.done():
            t.cancel()
        else:
            await event.reply("ℹ️ Koi tagging nahi chal rahi")
    elif cmd in ("img", "image") and allowed:
        if not arg:
            await event.reply("❌ Usage: `/sikuimg <prompt>`", parse_mode="md")
            return
        if not is_safe_prompt(arg):
            await event.reply("🚫 NSFW/explicit prompt allowed nahi hai")
            return
        await event.reply("🎨 Image ban rahi hai...")
        img, status = await generate_image(arg)
        if not img:
            await event.reply(f"❌ Image fail ({status}). Baad me try karo.")
            return
        bio = io.BytesIO(img)
        bio.name = "image.jpg"
        await client.send_file(chat_id, bio, caption=f"🎨 {arg[:200]}")
    elif cmd in ("voice", "tts") and allowed:
        if not arg:
            await event.reply("❌ Usage: `/sikuvoice <text>`", parse_mode="md")
            return
        if not await text_to_voice(client, arg, chat_id):
            await event.reply("❌ Voice generation fail")
    elif not allowed and cmd in ("tagall", "all", "stoptag", "img", "image", "voice", "tts"):
        await event.reply("⛔ Sirf owner/sudo")
    # unknown / owner-only cmd by non-owner => chup raho


# ===================== MAIN HANDLER =====================
@client.on(events.NewMessage())
async def handler(event):
    try:
        if event.is_channel and not event.is_group:
            return  # broadcast channels ignore
        if not (event.is_private or event.is_group):
            return

        sender_id = event.sender_id or 0
        text = (event.raw_text or "").strip()
        text_lower = text.lower()
        is_owner = event.out or sender_id == OWNER_ID or sender_id == me.id
        is_sudo = sender_id in sudo_users

        # ---------- commands (/siku...) ----------
        m = CMD_RE.match(text)
        if m:
            await handle_command(event, m.group(1).lower(), m.group(2) or "", is_owner, is_sudo)
            return

        if event.out:
            return  # apne normal messages pe kuch mat karo

        sender = await event.get_sender()
        if not sender or getattr(sender, "bot", False):
            return

        # ---------- stickers: seekho, aur kabhi kabhi sticker se jawab do ----------
        if event.sticker:
            learn_sticker(event.sticker)
            if state.get("ai_enabled", True) and await is_addressed(event, ""):
                if random.random() < 0.6 and global_rate_ok():
                    reply_times.append(time.time())
                    await maybe_send_sticker(client, event.chat_id, force=True)
            return

        if not text or text.startswith("/"):
            return
        if not state.get("ai_enabled", True):
            return
        if not await is_addressed(event, text_lower):
            return  # khud se kisi ko disturb nahi karna

        # ---------- rate limits ----------
        now = time.time()
        chat_id = event.chat_id
        if now - last_user_reply[(chat_id, sender_id)] < USER_COOLDOWN:
            return
        if now - last_chat_reply[chat_id] < CHAT_COOLDOWN:
            return
        if not global_rate_ok():
            return

        async with chat_locks[chat_id]:
            last_user_reply[(chat_id, sender_id)] = now
            last_chat_reply[chat_id] = now

            # mention hatao taaki AI ko clean text mile
            clean = text
            if me.username:
                clean = re.sub(rf"@{re.escape(me.username)}", "", clean, flags=re.I).strip()
            if len(clean) < 1:
                clean = "hi"
            speaker = (sender.first_name or sender.username or "User")[:30]

            # insaan jaisa: pehle "seen", phir soch ke reply
            try:
                await client.send_read_acknowledge(chat_id, event.message)
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.8, 2.5))

            reply = await get_ai_reply(chat_id, speaker, clean)
            if not reply:
                return

            reply_times.append(time.time())
            await send_human(event, reply)

            if random.random() < STICKER_CHANCE:
                await maybe_send_sticker(client, chat_id)

    except FloodWaitError as e:
        print(f"⏳ FloodWait {e.seconds}s")
        await asyncio.sleep(e.seconds + 1)
    except (ChatWriteForbiddenError, UserBannedInChannelError):
        pass
    except RPCError as e:
        print(f"⚠️ RPCError: {e}")
    except Exception as e:
        print(f"❌ Handler error: {e}")


# ===================== KEEP-ALIVE WEB SERVER (free hosts ke liye) =====================
async def start_web():
    if not PORT:
        return
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="userbot alive"))
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"🌐 Health server on :{PORT}")


# ===================== STARTUP =====================
async def main():
    global me
    providers = [n for n, ok in (("Gemini", gemini_client), ("Groq", GROQ_API_KEY),
                                 ("Mistral", MISTRAL_API_KEY), ("OpenRouter", OPENROUTER_API_KEY)) if ok]
    if not providers:
        print("❌ Koi AI provider configured nahi hai!")
        return
    print(f"🧠 AI chat: {' → '.join(providers)}")

    await start_web()

    while True:
        try:
            if SESSION_STRING:
                await client.connect()
                if not await client.is_user_authorized():
                    print("❌ SESSION_STRING invalid/expired. gen_session.py se naya banao.")
                    return
            else:
                await client.start(phone=PHONE or None)

            me = await client.get_me()
            if me.username:
                bot_names.add(me.username.lower())
            if me.first_name:
                bot_names.add(me.first_name.lower())
            print(f"👤 Logged in as: {me.first_name} (@{me.username}) | names: {sorted(bot_names)}")
            print(f"👑 Owner: {OWNER_ID} | Sudo: {len(sudo_users)} | AI: {state.get('ai_enabled', True)}")

            await load_sticker_packs(client)
            print("✅ Userbot is running!")
            await client.run_until_disconnected()
            break  # /sikustop se clean exit
        except ApiIdInvalidError:
            print("❌ Invalid API_ID/API_HASH")
            return
        except FloodWaitError as e:
            print(f"⏳ Startup FloodWait {e.seconds}s")
            await asyncio.sleep(e.seconds + 5)
        except Exception as e:
            print(f"❌ Connection problem: {e} — 15s me retry")
            await asyncio.sleep(15)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
