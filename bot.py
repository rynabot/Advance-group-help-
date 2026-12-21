import os
import re
import asyncio
from difflib import SequenceMatcher
from aiohttp import web
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import (
    UserNotParticipant,
    ChatAdminRequired,
    FloodWait,
    InputUserDeactivated,
    UserIsBlocked,
    PeerIdInvalid,
)
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# Render Environment Variables
API_ID = int(os.environ.get("API_ID"))
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")
ADMIN_ID = int(os.environ.get("ADMIN_ID"))
CHANNEL_USERNAME = os.environ.get("CHANNEL_USERNAME", "movies4u_backup").lstrip("@")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID"))

# Links & Welcome Photo
ADMIN_CONTACT_USERNAME = "admnsprt_bot"
ADMIN_CONTACT_URL = f"https://t.me/{ADMIN_CONTACT_USERNAME}"
MOVIE_GROUP_URL = "https://t.me/movies_4uz"
START_PHOTO_URL = "https://graph.org/file/ecec4922824cad7ffc232-4a7e8821133c847f5f.jpg"

app = Client("group_search_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# Cache for bot username (for Add Me To Your Group button)
BOT_USERNAME = None

# MongoDB Setup
mongo = AsyncIOMotorClient(MONGO_URI)
db = mongo["movie_group_bot"]
movies_col = db["movies"]
settings_col = db["settings"]
requests_col = db["requests"]
users_col = db["users"]
groups_col = db["groups"]

AUTO_DELETE_SECONDS = 300  # 5 minutes when ON

IGNORE_CHAT_WORDS = {
    "hi", "hii", "hiii", "hello", "hey", "bro", "bhai", "ok", "okay", "okk",
    "thanks", "thank you", "thx", "welcome", "good morning", "good night",
    "gm", "gn", "kaise ho", "kya hal hai", "admin", "help", "yes", "no", "nice"
}


def normalize_text(text: str) -> str:
    text = text.lower()
    text = re.sub(r'[^a-z0-9\s]', ' ', text)
    text = re.sub(r'([a-z])(\d)', r'\1 \2', text)
    text = re.sub(r'(\d)([a-z])', r'\1 \2', text)
    return re.sub(r'\s+', ' ', text).strip()


def extract_title_from_post(text: str) -> str:
    if not text:
        return ""
    first_line = ""
    for line in text.splitlines():
        clean = line.strip()
        if clean:
            first_line = clean
            break

    first_line = re.sub(r'^[^\w\(\[]+', '', first_line).strip()
    year_match = re.search(r'^(.*?\b(?:19\d{2}|20\d{2})\)?)', first_line)
    if year_match:
        title = year_match.group(1).strip()
    else:
        title = re.split(
            r'\b(s\d{1,2}|season|480p|720p|1080p|2160p|4k|hindi|english|tamil|telugu|dual|multi|audio|rating)\b',
            first_line,
            flags=re.IGNORECASE
        )[0].strip()

    title = re.sub(r'[\|\:\-]+$', '', title).strip()
    return title[:80] if len(title) >= 2 else ""


async def get_bot_username(client) -> str:
    global BOT_USERNAME
    if not BOT_USERNAME:
        me = await client.get_me()
        BOT_USERNAME = me.username
    return BOT_USERNAME


async def get_fsub_channel():
    doc = await settings_col.find_one({"_id": "fsub"})
    return doc.get("channel") if doc else None


async def is_autodelete_enabled() -> bool:
    doc = await settings_col.find_one({"_id": "autodelete"})
    return bool(doc.get("enabled", False)) if doc else False


async def is_group_admin(client, chat_id: int, user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        return False


def has_prohibited_link(message) -> bool:
    raw_text = message.text or message.caption or ""
    if re.search(r'(https?://|t\.me/|telegram\.me/|www\.|@[a-zA-Z0-9_]{4,})', raw_text, flags=re.IGNORECASE):
        return True
    entities = (message.entities or []) + (message.caption_entities or [])
    if any(e.type.name in ("URL", "TEXT_LINK", "MENTION") for e in entities):
        return True
    if getattr(message, "forward_from_chat", None):
        return True
    return False


async def save_user(user_id: int, first_name: str = ""):
    await users_col.update_one(
        {"_id": user_id},
        {"$set": {"first_name": first_name}},
        upsert=True
    )


async def save_group(chat_id: int, title: str = ""):
    await groups_col.update_one(
        {"_id": chat_id},
        {"$set": {"title": title}},
        upsert=True
    )


async def filter_and_clean_alive_movies(client, candidates: list):
    """Batch-check candidate msg_ids in the channel and auto-delete dead ones from MongoDB."""
    if not candidates:
        return []

    msg_ids = [doc["msg_id"] for doc in candidates if "msg_id" in doc]
    if not msg_ids:
        return candidates

    try:
        msgs = await client.get_messages(CHANNEL_ID, msg_ids)
        if not isinstance(msgs, list):
            msgs = [msgs]
    except Exception:
        return candidates

    alive_ids = set()
    dead_ids = []
    for mid, msg in zip(msg_ids, msgs):
        if msg and not getattr(msg, "empty", False):
            alive_ids.add(mid)
        else:
            dead_ids.append(mid)

    if dead_ids:
        await movies_col.delete_many({"msg_id": {"$in": dead_ids}})

    return [doc for doc in candidates if doc.get("msg_id") in alive_ids]


async def smart_search_movies(raw_query: str, client=None):
    clean_query = re.sub(
        r'\b(movie|movies|full|send|please|pls|link|download|watch|hd|hindi|dubbed)\b',
        '',
        raw_query,
        flags=re.IGNORECASE
    ).strip()
    if len(clean_query) < 2:
        clean_query = raw_query.strip()

    norm_q = normalize_text(clean_query)
    if len(norm_q) < 2 or norm_q in IGNORE_CHAT_WORDS:
        return [], clean_query, False

    q_words = [w for w in norm_q.split() if len(w) >= 1]
    if not q_words:
        return [], clean_query, False

    # 1. Fast Exact/All-Words Regex Match
    regex_filter = {"$and": [{"norm_title": {"$regex": re.escape(w)}} for w in q_words]}
    exact_matches = await movies_col.find(regex_filter).sort("msg_id", -1).limit(15).to_list(length=15)
    if exact_matches:
        if client is not None:
            exact_matches = await filter_and_clean_alive_movies(client, exact_matches)
        if exact_matches:
            return exact_matches, clean_query, True

    # 2. Fuzzy Spelling-Tolerant Fallback (with strict sequel/year number check)
    q_numbers = set(re.findall(r'\d+', norm_q))
    q_alpha_words = [w for w in q_words if not w.isdigit()]

    all_docs = await movies_col.find({}, {"title": 1, "norm_title": 1, "url": 1, "msg_id": 1}).sort("msg_id", -1).limit(1500).to_list(length=1500)
    scored = []
    compact_q = norm_q.replace(" ", "")

    for doc in all_docs:
        nt = doc.get("norm_title") or normalize_text(doc.get("title", ""))
        if not nt:
            continue

        # Strict number matching: if user typed a sequel/year number (e.g., "Jailer 2"),
        # the title MUST contain every number the user typed.
        if q_numbers:
            t_numbers = set(re.findall(r'\d+', nt))
            if not q_numbers.issubset(t_numbers):
                continue

        compact_t = nt.replace(" ", "")
        if compact_q in compact_t and len(compact_q) >= 3:
            scored.append((0.92, doc))
            continue

        full_ratio = SequenceMatcher(None, norm_q, nt).ratio()
        t_words = nt.split()
        words_to_score = q_alpha_words if q_alpha_words else q_words
        word_scores = []
        for qw in words_to_score:
            best_w = max((SequenceMatcher(None, qw, tw).ratio() for tw in t_words), default=0.0)
            word_scores.append(best_w)
        avg_word_ratio = sum(word_scores) / len(word_scores) if word_scores else 0.0

        best_score = max(full_ratio, avg_word_ratio)
        if best_score >= 0.75:
            scored.append((best_score, doc))

    scored.sort(key=lambda x: (-x[0], -x[1].get("msg_id", 0)))
    fuzzy_matches = [item[1] for item in scored[:10]]
    if client is not None and fuzzy_matches:
        fuzzy_matches = await filter_and_clean_alive_movies(client, fuzzy_matches)
    return fuzzy_matches, clean_query, True


async def schedule_auto_delete(messages: list, delay: int = AUTO_DELETE_SECONDS):
    await asyncio.sleep(delay)
    for m in messages:
        try:
            await m.delete()
        except Exception:
            pass


# ==========================================
# 1. PRIVATE HANDLER: ADMIN PANEL + USER WELCOME PHOTO & PM REPLY
# ==========================================
@app.on_message(filters.private)
async def private_handler(client, message):
    if not message.from_user:
        return

    user = message.from_user
    text = (message.text or "").strip()

    # Save every user who interacts with bot in PM for broadcast
    await save_user(user.id, user.first_name or "")

    # --- NON-ADMIN USERS ---
    if user.id != ADMIN_ID:
        if text.startswith("/start"):
            bot_user = await get_bot_username(client)
            add_group_url = f"https://t.me/{bot_user}?startgroup=true"
            start_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="✦ ᴀᴅᴅ ᴍᴇ ᴛᴏ ʏᴏᴜʀ ɢʀᴏᴜᴘ ✦", url=add_group_url)],
                [InlineKeyboardButton(text="💬 𝗖𝗢𝗡𝗧𝗔𝗖𝗧 𝗔𝗗𝗠𝗜𝗡", url=ADMIN_CONTACT_URL)]
            ])
            caption = (
                f"👋 ʜᴇʏ **{user.first_name}**!\n\n"
                f"ɪ'ᴍ ʏᴏᴜʀ ᴍᴏᴠɪᴇ ᴀꜱꜱɪꜱᴛᴀɴᴛ.\n"
                f"ᴀᴅᴅ ᴍᴇ ᴛᴏ ʏᴏᴜʀ ɢʀᴏᴜᴘ ᴀɴᴅ ꜱᴇᴇ ᴍʏ ᴍᴀɢɪᴄ! ✨\n\n"
                f"ᴀɴʏ ɪꜱꜱᴜᴇ ᴏʀ ᴍᴏᴠɪᴇ ʀᴇQᴜᴇꜱᴛ? ᴄᴏɴᴛᴀᴄᴛ ᴀᴅᴍɪɴ ʙᴇʟᴏᴡ."
            )
            try:
                await message.reply_photo(
                    photo=START_PHOTO_URL,
                    caption=caption,
                    reply_markup=start_kb
                )
            except Exception:
                await message.reply_text(
                    caption,
                    reply_markup=start_kb
                )
        else:
            pm_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="🎬 𝗝𝗢𝗜𝗡 𝗠𝗢𝗩𝗜𝗘 𝗚𝗥𝗢𝗨𝗣", url=MOVIE_GROUP_URL)],
                [InlineKeyboardButton(text="💬 𝗖𝗢𝗡𝗧𝗔𝗖𝗧 𝗔𝗗𝗠𝗜𝗡", url=ADMIN_CONTACT_URL)]
            ])
            await message.reply_text(
                "🍿 ᴍᴏᴠɪᴇꜱ ʏᴀʜᴀɴ ᴘᴍ ᴍᴇ ɴᴀʜɪ ᴍɪʟᴛɪ.\n\n"
                "ᴘʟᴇᴀꜱᴇ ʜᴀᴍᴀʀᴀ ᴍᴏᴠɪᴇ ɢʀᴏᴜᴘ ᴊᴏɪɴ ᴋᴀʀᴇɪɴ ᴀᴜʀ ᴡᴀʜᴀɴ ᴍᴏᴠɪᴇ ᴋᴀ ɴᴀᴀᴍ ʟɪᴋʜᴇɪɴ!\n"
                "ᴀɴʏ ɪꜱꜱᴜᴇ ᴏʀ ʀᴇQᴜᴇꜱᴛ? ᴄᴏɴᴛᴀᴄᴛ ᴀᴅᴍɪɴ.",
                reply_markup=pm_kb
            )
        return

    # --- REPLY TO REQUEST NOTIFICATION WITH CORRECT MOVIE NAME ---
    if message.reply_to_message and text and not text.startswith("/"):
        replied_text = message.reply_to_message.text or ""
        if "New Movie Request!" in replied_text:
            req_doc = None
            movie_match = re.search(r"Movie:\s*`?(.+?)`?\n", replied_text)
            if movie_match:
                req_movie = movie_match.group(1).strip()
                req_doc = await requests_col.find_one_and_update(
                    {"movie": req_movie, "status": "sent"},
                    {"$set": {"status": "processing"}},
                    sort=[("_id", -1)]
                )
            if not req_doc:
                req_doc = await requests_col.find_one_and_update(
                    {"status": "sent"},
                    {"$set": {"status": "processing"}},
                    sort=[("_id", -1)]
                )

            if not req_doc:
                return await message.reply_text("⚠️ Is request ka pending/sent record DB me nahi mila (ya pehle hi bheja ja chuka hai).")

            matched_movies, _, _ = await smart_search_movies(text, client=client)
            if not matched_movies:
                await requests_col.update_one({"_id": req_doc["_id"]}, {"$set": {"status": "sent"}})
                return await message.reply_text(
                    f"⚠️ `{text}` abhi channel/DB me nahi mili! Sahi naam check karein ya pehle `/index` chalayein."
                )

            if req_doc.get("bot_msg_id"):
                try:
                    await client.delete_messages(req_doc["chat_id"], req_doc["bot_msg_id"])
                except Exception:
                    pass

            top_movie = matched_movies[0]
            notify_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="⌜ ɢᴏ ᴛᴏ ꜰɪʟᴇ ⌟ →", url=top_movie["url"])]
            ])
            await client.send_message(
                req_doc["chat_id"],
                f"🎉 **Uploaded for [{req_doc['user_name']}](tg://user?id={req_doc['user_id']})!**\n🎬 **{top_movie['title']}**",
                reply_markup=notify_kb
            )
            await requests_col.update_one({"_id": req_doc["_id"]}, {"$set": {"status": "done"}})
            try:
                await message.reply_to_message.edit_text(
                    f"✅ **Direct Link Sent in Group!**\n🎬 **Movie:** `{top_movie['title']}`"
                )
            except Exception:
                pass
            return await message.reply_text(f"✅ Group me `{top_movie['title']}` ka link bhej diya gaya!")

    # --- ADMIN CONTROL PANEL ---
    if text == "/start":
        total_movies = await movies_col.count_documents({})
        total_users = await users_col.count_documents({})
        total_groups = await groups_col.count_documents({})
        fsub = await get_fsub_channel()
        fsub_status = f"@{fsub}" if fsub else "OFF"
        autodel_status = "ON (5 min)" if await is_autodelete_enabled() else "OFF"
        return await message.reply_text(
            f"🔐 **Private Group Search Bot Ready!**\n\n"
            f"📊 **Indexed Movies:** `{total_movies}`\n"
            f"👥 **PM Users:** `{total_users}`\n"
            f"💬 **Groups:** `{total_groups}`\n"
            f"📢 **Channel:** `@{CHANNEL_USERNAME}`\n"
            f"🔒 **Force-Sub:** `{fsub_status}`\n"
            f"🧹 **Auto-Delete Results:** `{autodel_status}`\n\n"
            f"**Admin Commands:**\n"
            f"• `/broadcast` (reply to msg) — Sabhi PM users ko broadcast\n"
            f"• `/gbroadcast` (reply to msg) — Sabhi groups me broadcast\n"
            f"• `/index <last_post_id>` — Purane posts index karein (e.g. `/index 1680`)\n"
            f"• `/autodelete on` ya `/autodelete off` — Auto-delete toggle karein\n"
            f"• `/fsub @channel` ya `/fsub off` — Force-Sub control karein\n"
            f"• `/del <movie name>` — Database se movie hatayein\n"
            f"• `/stats` — Total movies, users aur groups dekhein"
        )

    if text == "/stats":
        total_movies = await movies_col.count_documents({})
        total_users = await users_col.count_documents({})
        total_groups = await groups_col.count_documents({})
        return await message.reply_text(
            f"📊 **Bot Stats:**\n"
            f"• Indexed Movies: `{total_movies}`\n"
            f"• PM Users: `{total_users}`\n"
            f"• Groups: `{total_groups}`"
        )

    # --- PM BROADCAST ---
    if text == "/broadcast":
        if not message.reply_to_message:
            return await message.reply_text("ℹ️ Kisi message/photo/post ko **reply** karke `/broadcast` likhein.")
        target = message.reply_to_message
        all_users = await users_col.find({}, {"_id": 1}).to_list(length=None)
        if not all_users:
            return await message.reply_text("⚠️ Database me abhi koi PM user saved nahi hai.")

        status = await message.reply_text(f"📢 **PM Broadcast shuru...** (`{len(all_users)}` users)")
        sent, failed, removed = 0, 0, 0

        for u in all_users:
            uid = u["_id"]
            if uid == ADMIN_ID:
                continue
            try:
                await target.copy(uid)
                sent += 1
            except FloodWait as e:
                await asyncio.sleep(e.value)
                try:
                    await target.copy(uid)
                    sent += 1
                except Exception:
                    failed += 1
            except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
                await users_col.delete_one({"_id": uid})
                removed += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)

        return await status.edit_text(
            f"✅ **PM Broadcast Complete!**\n\n"
            f"• Sent: `{sent}`\n"
            f"• Failed: `{failed}`\n"
            f"• Blocked/Cleaned: `{removed}`"
        )

    # --- GROUP BROADCAST ---
    if text == "/gbroadcast":
        if not message.reply_to_message:
            return await message.reply_text("ℹ️ Kisi message/photo/post ko **reply** karke `/gbroadcast` likhein.")
        target = message.reply_to_message
        all_groups = await groups_col.find({}, {"_id": 1}).to_list(length=None)
        if not all_groups:
            return await message.reply_text("⚠️ Database me abhi koi group saved nahi hai.")

        status = await message.reply_text(f"📢 **Group Broadcast shuru...** (`{len(all_groups)}` groups)")
        sent, failed = 0, 0

        for g in all_groups:
            gid = g["_id"]
            try:
                await target.copy(gid)
                sent += 1
            except FloodWait as e:
                await asyncio.sleep(e.value)
                try:
                    await target.copy(gid)
                    sent += 1
                except Exception:
                    failed += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.2)

        return await status.edit_text(
            f"✅ **Group Broadcast Complete!**\n\n"
            f"• Sent: `{sent}`\n"
            f"• Failed: `{failed}`"
        )

    if text.startswith("/autodelete"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in ("on", "off"):
            return await message.reply_text("ℹ️ Use: `/autodelete on` ya `/autodelete off`")
        state = parts[1].strip().lower() == "on"
        await settings_col.update_one({"_id": "autodelete"}, {"$set": {"enabled": state}}, upsert=True)
        return await message.reply_text(
            f"✅ **Auto-Delete {'ON (5 minute)' if state else 'OFF'} kar diya gaya hai.**"
        )

    if text.startswith("/fsub"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text("ℹ️ Use: `/fsub @channel_username` ya `/fsub off`")
        arg = parts[1].strip()
        if arg.lower() == "off":
            await settings_col.delete_one({"_id": "fsub"})
            return await message.reply_text("✅ **Force-Sub OFF kar diya gaya hai.**")
        ch = arg.replace("https://t.me/", "").lstrip("@").strip("/")
        await settings_col.update_one({"_id": "fsub"}, {"$set": {"channel": ch}}, upsert=True)
        return await message.reply_text(f"✅ **Force-Sub ON:** Ab users ko search karne ke liye `@{ch}` join karna hoga.")

    if text.startswith("/del"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            return await message.reply_text("ℹ️ Use: `/del Pushpa`")
        query = re.escape(parts[1].strip())
        res = await movies_col.delete_many({"title": {"$regex": query, "$options": "i"}})
        return await message.reply_text(f"🗑 `{res.deleted_count}` matching movie(s) database se delete kar di gayi.")

    if text.startswith("/index"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip().isdigit():
            return await message.reply_text("ℹ️ Channel ke last post ka number dein, jaise: `/index 1680`")
        last_id = int(parts[1].strip())
        status = await message.reply_text(f"⏳ **1 se {last_id} tak posts index ho rahe hain...**")

        indexed = 0
        for batch_start in range(1, last_id + 1, 100):
            ids = list(range(batch_start, min(batch_start + 100, last_id + 1)))
            try:
                msgs = await client.get_messages(CHANNEL_ID, ids)
                for msg in msgs:
                    if not msg or msg.empty:
                        continue
                    content = msg.caption or msg.text or ""
                    title = extract_title_from_post(content)
                    if title:
                        post_url = f"https://t.me/{CHANNEL_USERNAME}/{msg.id}"
                        await movies_col.update_one(
                            {"msg_id": msg.id},
                            {"$set": {"title": title, "norm_title": normalize_text(title), "url": post_url}},
                            upsert=True
                        )
                        indexed += 1
            except Exception:
                pass
            await asyncio.sleep(1)

        return await status.edit_text(f"✅ **Indexing Complete!** Total `{indexed}` movies database me save ho gayi.")


# ==========================================
# 2. AUTO-INDEX ONLY FROM YOUR OFFICIAL CHANNEL
# ==========================================
@app.on_message(filters.chat(CHANNEL_ID))
async def auto_index_channel_post(client, message):
    content = message.caption or message.text or ""
    title = extract_title_from_post(content)
    if not title:
        return
    post_url = f"https://t.me/{CHANNEL_USERNAME}/{message.id}"
    await movies_col.update_one(
        {"msg_id": message.id},
        {"$set": {"title": title, "norm_title": normalize_text(title), "url": post_url}},
        upsert=True
    )


# Auto-update DB if a channel post is edited
@app.on_edited_message(filters.chat(CHANNEL_ID))
async def auto_index_edited_channel_post(client, message):
    content = message.caption or message.text or ""
    title = extract_title_from_post(content)
    if not title:
        return
    post_url = f"https://t.me/{CHANNEL_USERNAME}/{message.id}"
    await movies_col.update_one(
        {"msg_id": message.id},
        {"$set": {"title": title, "norm_title": normalize_text(title), "url": post_url}},
        upsert=True
    )


# Block indexing & auto-leave if someone adds bot to an unauthorized channel
@app.on_message(filters.channel & ~filters.chat(CHANNEL_ID))
async def unauthorized_channel_guard(client, message):
    try:
        await client.leave_chat(message.chat.id)
    except Exception:
        pass


# ==========================================
# 3. EDITED MESSAGE ANTI-LINK GUARD
# ==========================================
@app.on_edited_message(filters.group & ~filters.service)
async def edited_group_guard(client, message):
    if not message.from_user:
        return
    if has_prohibited_link(message):
        if not await is_group_admin(client, message.chat.id, message.from_user.id):
            try:
                await message.delete()
            except Exception:
                pass


# ==========================================
# 4. GROUP ANTI-LINK + CLEAN /START GUARD + SEARCH
# ==========================================
@app.on_message(filters.group & ~filters.service)
async def group_handler(client, message):
    if not message.from_user:
        return

    # Save group ID for /gbroadcast
    await save_group(message.chat.id, message.chat.title or "")

    user_id = message.from_user.id
    raw_text = message.text or message.caption or ""
    if not raw_text:
        return

    query = raw_text.strip()

    # Delete /start or /start@bot spam in group from non-admins
    if query.startswith("/"):
        if not await is_group_admin(client, message.chat.id, user_id):
            try:
                await message.delete()
            except Exception:
                pass
        return

    # --- A. ANTI-LINK / ANTI-@ / CHANNEL FORWARD GUARD ---
    if has_prohibited_link(message):
        if not await is_group_admin(client, message.chat.id, user_id):
            try:
                await message.delete()
            except Exception:
                pass
        return

    # --- B. MOVIE SEARCH (with live auto-clean of deleted channel posts) ---
    if len(query) < 3:
        return

    results, clean_query, is_valid_query = await smart_search_movies(query, client=client)
    if not is_valid_query:
        return

    # Force Subscribe Check
    fsub_ch = await get_fsub_channel()
    if fsub_ch and user_id != ADMIN_ID:
        try:
            member = await client.get_chat_member(fsub_ch, user_id)
            if member.status in (ChatMemberStatus.BANNED, ChatMemberStatus.LEFT):
                raise UserNotParticipant
        except UserNotParticipant:
            join_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="📢 𝗝𝗼𝗶𝗻 𝗖𝗵𝗮𝗻𝗻𝗲𝗹 𝗙𝗶𝗿𝘀𝘁", url=f"https://t.me/{fsub_ch}")]
            ])
            warn = await message.reply_text(
                f"👋 **{message.from_user.mention}**, movie link pane ke liye pehle hamara channel join karein aur phir se movie ka naam likhein!",
                reply_markup=join_kb
            )
            asyncio.create_task(schedule_auto_delete([warn], delay=25))
            return
        except ChatAdminRequired:
            pass
        except Exception:
            pass

    # If No Results Found -> Duplicate-Safe Request + Clean "Notify When Available" Button
    if not results:
        norm_movie = normalize_text(clean_query[:60])
        existing_req = await requests_col.find_one({
            "chat_id": message.chat.id,
            "user_id": user_id,
            "norm_movie": norm_movie,
            "status": {"$in": ["pending", "sent", "processing"]}
        })

        if existing_req:
            if existing_req.get("status") in ("sent", "processing"):
                sent = await message.reply_text(
                    f"✅ **Request Already Sent!**\n🎬 **Movie:** `{existing_req['movie']}`\n⏳ Upload hone par aapko direct link mil jayega."
                )
                if await is_autodelete_enabled():
                    asyncio.create_task(schedule_auto_delete([sent, message]))
                return
            req_id = str(existing_req["_id"])
            req_oid = existing_req["_id"]
        else:
            req_doc = await requests_col.insert_one({
                "chat_id": message.chat.id,
                "user_id": user_id,
                "user_name": message.from_user.first_name,
                "movie": clean_query[:60],
                "norm_movie": norm_movie,
                "status": "pending",
                "bot_msg_id": None
            })
            req_id = str(req_doc.inserted_id)
            req_oid = req_doc.inserted_id

        no_res_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="ɴᴏᴛɪꜰʏ 🔔 ᴡʜᴇɴ ᴀᴠᴀɪʟᴀʙʟᴇ", callback_data=f"req_admin:{req_id}")]
        ])
        sent = await message.reply_text(
            "🔎 <b>𝗡𝗢 𝗥𝗘𝗦𝗨𝗟𝗧𝗦 𝗙𝗢𝗨𝗡𝗗!</b>\n\n"
            "<blockquote><b>ᴛʜɪꜱ ᴍᴏᴠɪᴇ ɪꜱɴ'ᴛ ᴀᴠᴀɪʟᴀʙʟᴇ ʀɪɢʜᴛ ɴᴏᴡ.\n"
            "ᴡᴇ'ʟʟ ᴜᴘʟᴏᴀᴅ ɪᴛ ᴀꜱ ꜱᴏᴏɴ ᴀꜱ ᴘᴏꜱꜱɪʙʟᴇ ⚡️\n"
            "ᴛᴀᴘ ʙᴇʟᴏᴡ 👇 ᴛᴏ ꜱᴇɴᴅ ᴀɴ ᴜᴘʟᴏᴀᴅ ʀᴇǫᴜᴇꜱᴛ.</b></blockquote>",
            reply_markup=no_res_kb,
            parse_mode=ParseMode.HTML
        )
        await requests_col.update_one({"_id": req_oid}, {"$set": {"bot_msg_id": sent.id}})
        if await is_autodelete_enabled():
            asyncio.create_task(schedule_auto_delete([sent, message]))
        return

    # Clean Button Results
    # Clean Button Results
    if len(results) == 1:
        item = results[0]
        result_text = f"🎬 **{item['title']}**"
        buttons = [
            [InlineKeyboardButton(text="📂→⌜ ɢᴏ ᴛᴏ ꜰɪʟᴇ ⌟", url=item["url"])]
        ]
    else:
        lines = []
        buttons = []
        for idx, item in enumerate(results, start=1):
            lines.append(f"**{idx}.** 🎬 **{item['title']}**")
            buttons.append([
                InlineKeyboardButton(text=f"{idx}• 📂→⌜ ɢᴏ ᴛᴏ ꜰɪʟᴇ ⌟", url=item["url"])
            ])
        result_text = "\n".join(lines)

    sent = await message.reply_text(
        result_text,
        reply_markup=InlineKeyboardMarkup(buttons)
    )

    if await is_autodelete_enabled():
        asyncio.create_task(schedule_auto_delete([sent, message]))


# ==========================================
# 5. CALLBACKS: ATOMIC REQUEST TO ADMIN & DIRECT BUTTON NOTIFY
# ==========================================
@app.on_callback_query()
async def callback_handler(client, callback_query):
    data = callback_query.data or ""
    from bson import ObjectId

    if data.startswith("req_admin:"):
        req_id = data.split(":", 1)[1]
        try:
            oid = ObjectId(req_id)
        except Exception:
            return await callback_query.answer("⚠️ Ye request expire ho gayi hai.", show_alert=True)

        doc = await requests_col.find_one({"_id": oid})
        if not doc:
            return await callback_query.answer("⚠️ Ye request expire ho gayi hai.", show_alert=True)

        if callback_query.from_user.id != doc["user_id"] and callback_query.from_user.id != ADMIN_ID:
            return await callback_query.answer("⚠️ Sirf jisne movie search ki hai wahi request bhej sakta hai.", show_alert=True)

        # Atomic lock: only ONE click can transition pending -> sent
        updated_doc = await requests_col.find_one_and_update(
            {"_id": oid, "status": "pending"},
            {"$set": {"status": "sent"}}
        )
        if not updated_doc:
            if doc.get("status") == "done":
                return await callback_query.answer("✅ Ye movie pehle hi upload hokar bheji ja chuki hai!", show_alert=True)
            return await callback_query.answer("✅ Request pehle hi Admin ko bhej di gayi hai!", show_alert=True)

        admin_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="✅ Uploaded (Send Link to User)", callback_data=f"req_done:{req_id}")]
        ])
        await client.send_message(
            ADMIN_ID,
            f"📩 **New Movie Request!**\n\n"
            f"🎬 **Movie:** `{updated_doc['movie']}`\n"
            f"👤 **User:** [{updated_doc['user_name']}](tg://user?id={updated_doc['user_id']})\n\n"
            f"Channel me upload karne ke baad neeche button dabayein:",
            reply_markup=admin_kb
        )
        await callback_query.message.edit_text(
            f"✅ **Request Sent to Admin!**\n🎬 **Movie:** `{updated_doc['movie']}`\n⏳ Upload hone par aapko direct link mil jayega."
        )
        return await callback_query.answer("✅ Request Admin ko bhej di gayi!", show_alert=False)

    if data.startswith("req_done:"):
        if callback_query.from_user.id != ADMIN_ID:
            return
        req_id = data.split(":", 1)[1]
        try:
            oid = ObjectId(req_id)
        except Exception:
            return await callback_query.answer("⚠️ Request record nahi mila.", show_alert=True)

        # Atomic lock: only ONE click can transition sent -> processing
        doc = await requests_col.find_one_and_update(
            {"_id": oid, "status": "sent"},
            {"$set": {"status": "processing"}}
        )
        if not doc:
            existing = await requests_col.find_one({"_id": oid})
            if not existing:
                return await callback_query.answer("⚠️ Request record nahi mila.", show_alert=True)
            if existing.get("status") == "done":
                return await callback_query.answer("✅ Ye link pehle hi group me bheja ja chuka hai!", show_alert=True)
            return await callback_query.answer("⏳ Ye request abhi process ho rahi hai, please wait.", show_alert=True)

        # Auto-find the newly uploaded (and live) movie from DB so we attach the direct button!
        matched_movies, _, _ = await smart_search_movies(doc["movie"], client=client)

        if not matched_movies:
            # Revert status back to 'sent' so admin can try again after uploading
            await requests_col.update_one({"_id": oid}, {"$set": {"status": "sent"}})
            return await callback_query.answer(
                "⚠️ Ye movie abhi channel/DB me nahi mili! Pehle channel me upload karein phir ye button dabayein.",
                show_alert=True
            )

        # Delete the old "Request Sent to Admin!" message from the group to keep chat clean
        if doc.get("bot_msg_id"):
            try:
                await client.delete_messages(doc["chat_id"], doc["bot_msg_id"])
            except Exception:
                pass

        top_movie = matched_movies[0]
        notify_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="⌜ ɢᴏ ᴛᴏ ꜰɪʟᴇ ⌟ →", url=top_movie["url"])]
        ])

        await client.send_message(
            doc["chat_id"],
            f"🎉 **Uploaded for [{doc['user_name']}](tg://user?id={doc['user_id']})!**\n🎬 **{top_movie['title']}**",
            reply_markup=notify_kb
        )

        await requests_col.update_one({"_id": oid}, {"$set": {"status": "done"}})

        await callback_query.message.edit_text(
            f"✅ **Direct Link Sent in Group!**\n🎬 **Movie:** `{top_movie['title']}`"
        )
        return await callback_query.answer("✅ Direct download button group me bhej diya gaya!", show_alert=False)


# ==========================================
# 6. RENDER HEALTH CHECK SERVER
# ==========================================
async def health_check(request):
    return web.Response(text="Group Movie Search Bot is Running!")


async def main():
    web_app = web.Application()
    web_app.router.add_get("/", health_check)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 7860)
    await site.start()

    await app.start()
    print("Group Search Bot started successfully!")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
