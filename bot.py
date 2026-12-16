import os
import re
import asyncio
from difflib import SequenceMatcher
from aiohttp import web
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import UserNotParticipant, ChatAdminRequired
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# Render Environment Variables
API_ID = int(os.environ.get("API_ID"))
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")
ADMIN_ID = int(os.environ.get("ADMIN_ID"))
CHANNEL_USERNAME = os.environ.get("CHANNEL_USERNAME", "movies4u_backup").lstrip("@")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID"))

app = Client("group_search_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# MongoDB Setup
mongo = AsyncIOMotorClient(MONGO_URI)
db = mongo["movie_group_bot"]
movies_col = db["movies"]
settings_col = db["settings"]
requests_col = db["requests"]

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


async def smart_search_movies(raw_query: str):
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
        return exact_matches, clean_query, True

    # 2. Fuzzy Spelling-Tolerant Fallback
    all_docs = await movies_col.find({}, {"title": 1, "norm_title": 1, "url": 1, "msg_id": 1}).sort("msg_id", -1).limit(1500).to_list(length=1500)
    scored = []
    compact_q = norm_q.replace(" ", "")

    for doc in all_docs:
        nt = doc.get("norm_title") or normalize_text(doc.get("title", ""))
        if not nt:
            continue
        compact_t = nt.replace(" ", "")

        if compact_q in compact_t and len(compact_q) >= 3:
            scored.append((0.92, doc))
            continue

        full_ratio = SequenceMatcher(None, norm_q, nt).ratio()
        t_words = nt.split()
        word_scores = []
        for qw in q_words:
            best_w = max((SequenceMatcher(None, qw, tw).ratio() for tw in t_words), default=0.0)
            word_scores.append(best_w)
        avg_word_ratio = sum(word_scores) / len(word_scores) if word_scores else 0.0

        best_score = max(full_ratio, avg_word_ratio)
        if best_score >= 0.72:
            scored.append((best_score, doc))

    scored.sort(key=lambda x: (-x[0], -x[1].get("msg_id", 0)))
    fuzzy_matches = [item[1] for item in scored[:10]]
    return fuzzy_matches, clean_query, True


async def schedule_auto_delete(messages: list, delay: int = AUTO_DELETE_SECONDS):
    await asyncio.sleep(delay)
    for m in messages:
        try:
            await m.delete()
        except Exception:
            pass


# ==========================================
# 1. PRIVATE ADMIN CONTROL PANEL (Silent for others)
# ==========================================
@app.on_message(filters.private)
async def private_admin_handler(client, message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    text = (message.text or "").strip()

    if text == "/start":
        total = await movies_col.count_documents({})
        fsub = await get_fsub_channel()
        fsub_status = f"@{fsub}" if fsub else "OFF"
        autodel_status = "ON (5 min)" if await is_autodelete_enabled() else "OFF"
        return await message.reply_text(
            f"🔐 **Private Group Search Bot Ready!**\n\n"
            f"📊 **Indexed Movies:** `{total}`\n"
            f"📢 **Channel:** `@{CHANNEL_USERNAME}`\n"
            f"🔒 **Force-Sub:** `{fsub_status}`\n"
            f"🧹 **Auto-Delete Results:** `{autodel_status}`\n\n"
            f"**Admin Commands:**\n"
            f"• `/index <last_post_id>` — Purane posts index karein (e.g. `/index 1680`)\n"
            f"• `/autodelete on` ya `/autodelete off` — Auto-delete toggle karein\n"
            f"• `/fsub @channel` ya `/fsub off` — Force-Sub control karein\n"
            f"• `/del <movie name>` — Database se movie hatayein\n"
            f"• `/stats` — Total indexed posts dekhein"
        )

    if text == "/stats":
        total = await movies_col.count_documents({})
        return await message.reply_text(f"📊 **Total Indexed Movies in DB:** `{total}`")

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
# 2. AUTO-INDEX NEW CHANNEL POSTS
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

    # --- B. MOVIE SEARCH ---
    if len(query) < 3:
        return

    results, clean_query, is_valid_query = await smart_search_movies(query)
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

    # If No Results Found -> Show "Request To Admin" Button
    if not results:
        req_doc = await requests_col.insert_one({
            "chat_id": message.chat.id,
            "user_id": user_id,
            "user_name": message.from_user.first_name,
            "movie": clean_query[:60],
            "status": "pending",
            "bot_msg_id": None
        })
        req_id = str(req_doc.inserted_id)
        no_res_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="🎯 𝗥𝗲𝗾𝘂𝗲𝘀𝘁 𝗧𝗼 𝗔𝗱𝗺𝗶𝗻 🎯", callback_data=f"req_admin:{req_id}")]
        ])
        sent = await message.reply_text(
            "⚠️ **No Results Found!**",
            reply_markup=no_res_kb
        )
        await requests_col.update_one({"_id": req_doc.inserted_id}, {"$set": {"bot_msg_id": sent.id}})
        if await is_autodelete_enabled():
            asyncio.create_task(schedule_auto_delete([sent, message]))
        return

    # Clean Button Results
    if len(results) == 1:
        item = results[0]
        result_text = f"🎬 **{item['title']}**"
        buttons = [
            [InlineKeyboardButton(text="📥 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱 / 𝗪𝗮𝘁𝗰𝗵 🍿", url=item["url"])]
        ]
    else:
        lines = []
        buttons = []
        for idx, item in enumerate(results, start=1):
            lines.append(f"**{idx}.** 🎬 **{item['title']}**")
            buttons.append([
                InlineKeyboardButton(text=f"📥 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱 / 𝗪𝗮𝘁𝗰𝗵 🍿 ({idx})", url=item["url"])
            ])
        result_text = "\n".join(lines)

    sent = await message.reply_text(
        result_text,
        reply_markup=InlineKeyboardMarkup(buttons)
    )

    if await is_autodelete_enabled():
        asyncio.create_task(schedule_auto_delete([sent, message]))


# ==========================================
# 5. CALLBACKS: REQUEST TO ADMIN & DIRECT BUTTON NOTIFY
# ==========================================
@app.on_callback_query()
async def callback_handler(client, callback_query):
    data = callback_query.data or ""
    from bson import ObjectId

    if data.startswith("req_admin:"):
        req_id = data.split(":", 1)[1]
        try:
            doc = await requests_col.find_one({"_id": ObjectId(req_id)})
        except Exception:
            doc = None

        if not doc:
            return await callback_query.answer("⚠️ Ye request expire ho gayi hai.", show_alert=True)

        if callback_query.from_user.id != doc["user_id"] and callback_query.from_user.id != ADMIN_ID:
            return await callback_query.answer("⚠️ Sirf jisne movie search ki hai wahi request bhej sakta hai.", show_alert=True)

        if doc.get("status") == "sent":
            return await callback_query.answer("✅ Request pehle hi Admin ko bhej di gayi hai!", show_alert=True)

        await requests_col.update_one({"_id": ObjectId(req_id)}, {"$set": {"status": "sent"}})

        admin_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="✅ Uploaded (Send Link to User)", callback_data=f"req_done:{req_id}")]
        ])
        await client.send_message(
            ADMIN_ID,
            f"📩 **New Movie Request!**\n\n"
            f"🎬 **Movie:** `{doc['movie']}`\n"
            f"👤 **User:** [{doc['user_name']}](tg://user?id={doc['user_id']})\n\n"
            f"Channel me upload karne ke baad neeche button dabayein:",
            reply_markup=admin_kb
        )
        await callback_query.message.edit_text(
            f"✅ **Request Sent to Admin!**\n🎬 **Movie:** `{doc['movie']}`\n⏳ Upload hone par aapko direct link mil jayega."
        )
        return await callback_query.answer("✅ Request Admin ko bhej di gayi!", show_alert=False)

    if data.startswith("req_done:"):
        if callback_query.from_user.id != ADMIN_ID:
            return
        req_id = data.split(":", 1)[1]
        try:
            doc = await requests_col.find_one({"_id": ObjectId(req_id)})
        except Exception:
            doc = None

        if not doc:
            return await callback_query.answer("⚠️ Request record nahi mila.", show_alert=True)

        # Auto-find the newly uploaded movie from DB so we attach the direct button!
        matched_movies, _, _ = await smart_search_movies(doc["movie"])

        if not matched_movies:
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
            [InlineKeyboardButton(text="📥 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱 / 𝗪𝗮𝘁𝗰𝗵 🍿", url=top_movie["url"])]
        ])

        await client.send_message(
            doc["chat_id"],
            f"🎉 **Uploaded for [{doc['user_name']}](tg://user?id={doc['user_id']})!**\n🎬 **{top_movie['title']}**",
            reply_markup=notify_kb
        )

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
