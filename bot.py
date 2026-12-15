import os
import re
import asyncio
from aiohttp import web
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.errors import UserNotParticipant, ChatAdminRequired
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# Render Environment Variables
API_ID = int(os.environ.get("API_ID"))
API_HASH = os.environ.get("API_HASH")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")
ADMIN_ID = int(os.environ.get("ADMIN_ID"))
CHANNEL_USERNAME = os.environ.get("CHANNEL_USERNAME", "movies_4uz").lstrip("@")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID"))

app = Client("group_search_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# MongoDB Setup
mongo = AsyncIOMotorClient(MONGO_URI)
db = mongo["movie_group_bot"]
movies_col = db["movies"]
settings_col = db["settings"]


def extract_title_from_post(text: str) -> str:
    if not text:
        return ""
    first_line = ""
    for line in text.splitlines():
        clean = line.strip()
        if clean:
            first_line = clean
            break

    # Remove leading symbols like 🎬, ⦿, *, etc.
    first_line = re.sub(r'^[^\w\(\[]+', '', first_line).strip()
    # Keep title + (year) if present, strip trailing tags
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


async def is_group_admin(client, chat_id: int, user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        return False


# ==========================================
# 1. PRIVATE ADMIN CONTROL PANEL (Silent for others)
# ==========================================
@app.on_message(filters.private)
async def private_admin_handler(client, message):
    # Strictly ignore everyone except ADMIN_ID
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    text = (message.text or "").strip()

    if text == "/start":
        total = await movies_col.count_documents({})
        fsub = await get_fsub_channel()
        fsub_status = f"@{fsub}" if fsub else "OFF"
        return await message.reply_text(
            f"🔐 **Private Group Search Bot Ready!**\n\n"
            f"📊 **Indexed Movies:** `{total}`\n"
            f"📢 **Channel:** `@{CHANNEL_USERNAME}`\n"
            f"🔒 **Force-Sub:** `{fsub_status}`\n\n"
            f"**Admin Commands:**\n"
            f"• `/index <last_post_id>` — Channel ke purane posts index karein (e.g. `/index 500`)\n"
            f"• `/fsub @channel` — Force-Sub ON karein\n"
            f"• `/fsub off` — Force-Sub OFF karein\n"
            f"• `/del <movie name>` — Database se movie hatayein\n"
            f"• `/stats` — Total indexed posts dekhein"
        )

    if text == "/stats":
        total = await movies_col.count_documents({})
        return await message.reply_text(f"📊 **Total Indexed Movies in DB:** `{total}`")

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
            return await message.reply_text("ℹ️ Channel ke last post ka number dein, jaise: `/index 250`")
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
                            {"$set": {"title": title, "url": post_url}},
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
        {"$set": {"title": title, "url": post_url}},
        upsert=True
    )


# ==========================================
# 3. GROUP ANTI-LINK + BUTTON MOVIE SEARCH
# ==========================================
@app.on_message(filters.group & ~filters.service)
async def group_handler(client, message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    raw_text = message.text or message.caption or ""
    if not raw_text:
        return

    # --- A. ANTI-LINK / ANTI-@ / CHANNEL FORWARD GUARD ---
    has_link = bool(re.search(r'(https?://|t\.me/|telegram\.me/|www\.|@[a-zA-Z0-9_]{4,})', raw_text, flags=re.IGNORECASE))
    has_entities = any(
        e.type.name in ("URL", "TEXT_LINK", "MENTION")
        for e in (message.entities or message.caption_entities or [])
    )
    is_forwarded_channel = bool(message.forward_from_chat)

    if has_link or has_entities or is_forwarded_channel:
        if not await is_group_admin(client, message.chat.id, user_id):
            try:
                await message.delete()
            except Exception:
                pass
        return

    # --- B. MOVIE SEARCH (BUTTON RESULTS ONLY) ---
    query = raw_text.strip()
    # Ignore very short messages (hi, ok) or slash commands
    if len(query) < 3 or query.startswith("/"):
        return

    # Clean common filler words like "movie", "send", "please", "hindi"
    clean_query = re.sub(r'\b(movie|movies|full|send|please|pls|link|download|watch|hd|hindi|dubbed)\b', '', query, flags=re.IGNORECASE).strip()
    if len(clean_query) < 2:
        clean_query = query

    # Search in MongoDB (All words must match in any order)
    words = [re.escape(w) for w in clean_query.split() if len(w) >= 2]
    if not words:
        return

    regex_filter = {"$and": [{"title": {"$regex": w, "$options": "i"}} for w in words]}
    results = await movies_col.find(regex_filter).sort("msg_id", -1).limit(8).to_list(length=8)

    # Rule 5: Agar movie database me nahi hai toh group me koi reply nahi karna
    if not results:
        return

    # Rule 6: Force Subscribe Check
    fsub_ch = await get_fsub_channel()
    if fsub_ch and user_id != ADMIN_ID:
        try:
            member = await client.get_chat_member(fsub_ch, user_id)
            if member.status in (ChatMemberStatus.BANNED, ChatMemberStatus.LEFT):
                raise UserNotParticipant
        except UserNotParticipant:
            join_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="📢 Join Channel First", url=f"https://t.me/{fsub_ch}")]
            ])
            warn = await message.reply_text(
                f"👋 **{message.from_user.mention}**, movie link pane ke liye pehle hamara channel join karein aur phir se movie ka naam likhein!",
                reply_markup=join_kb
            )
            await asyncio.sleep(25)
            try:
                await warn.delete()
            except Exception:
                pass
            return
        except ChatAdminRequired:
            pass
        except Exception:
            pass

    # Rule 4: Button Results (Movie Name with Year + 📁 Download / Watch 📺)
    buttons = []
    for item in results:
        btn_label = f"{item['title']} • 📁 Download / Watch 📺"
        buttons.append([InlineKeyboardButton(text=btn_label, url=item["url"])])

    await message.reply_text(
        f"🎬 **Search Results for:** `{clean_query}`\n👇 **Click button to Open / Download:**",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


# ==========================================
# 4. RENDER HEALTH CHECK SERVER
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
