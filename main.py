import asyncio, datetime, io, json, logging, os, re, shutil, threading, time, zipfile
from html import escape

import requests
from flask import Flask, abort, redirect, send_from_directory
from telegram import ChatMember, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.error import Conflict, TelegramError
from telegram.ext import Application, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, PicklePersistence, PersistenceInput, filters

# Needs: pip install -U "python-telegram-bot>=22.7" flask requests

# ─── CONFIG ───  (environment variable, or paste between the quotes)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9282849224:AAHfgQa5R2h9aLrL_fvNGUHbqBqnK9xmAjs")
OWNER_ID = int(os.environ.get("OWNER_ID") or "9113989281")

DATA_DIR = os.environ.get("DATA_DIR", ".")  # on Render: the disk mount path
DATA_FILE = os.path.join(DATA_DIR, "data.json")
FORCE_SUB_FILE = os.path.join(DATA_DIR, "force_sub.json")
SITES_DIR = os.path.abspath(os.path.join(DATA_DIR, "sites"))
MAX_UPLOAD = 20 * 1024 * 1024      # Telegram bot download limit
MAX_UNZIPPED = 50 * 1024 * 1024
MAX_FILES = 500
MAX_NAME = 40                      # keeps callback_data under 64 bytes
RESERVED = {"ping"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # INFO would log the token
logger = logging.getLogger(__name__)
os.makedirs(SITES_DIR, exist_ok=True)

B_UPLOAD, B_SITES, B_HELP, B_STATUS, B_ADMIN, B_CANCEL = (
    "📤 Upload Website", "🌐 My Websites", "❓ Help", "📊 Status", "⚙️ Admin Panel", "❌ Cancel")


# ─── Storage ───
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)  # atomic: Flask never reads a half-written file


def load_data():
    db = read_json(DATA_FILE, {})
    for key, empty in (("users", {}), ("sites", {}), ("banned", []), ("premium", []), ("limits", {})):
        db.setdefault(key, empty)
    return db


def save_data(db):
    write_json(DATA_FILE, db)


def load_force_sub():
    fs = read_json(FORCE_SUB_FILE, {})
    fs.setdefault("chats", [])
    fs.setdefault("requests", {})
    old = fs.pop("channel", None)  # setting saved by the previous version
    if old:
        fs["chats"].append({"chat_id": f"@{old}", "title": f"@{old}", "link": f"https://t.me/{old}"})
    fs.pop("enabled", None)
    return fs


def save_force_sub(fs):
    write_json(FORCE_SUB_FILE, fs)


# ─── Helpers ───
def box(title, emoji="📌"):
    return f"╔══════════════════════╗\n   {emoji} {title}\n╚══════════════════════╝\n"


def btn(text, style="primary", data=None, url=None):
    return InlineKeyboardButton(text, style=style, callback_data=data, url=url)


def user_sites(uid):
    return {s: i for s, i in load_data()["sites"].items() if i.get("user_id") == str(uid)}


def get_limit(uid):
    db = load_data()
    if int(uid) == OWNER_ID or str(uid) in db["premium"]:
        return -1
    return db["limits"].get(str(uid), 1)


def can_upload(uid):
    limit = get_limit(uid)
    return limit == -1 or len(user_sites(uid)) < limit


def is_banned(uid):
    return str(uid) in load_data()["banned"]


def get_kb(uid):
    rows = [[KeyboardButton(B_UPLOAD, style="success")],
            [KeyboardButton(B_SITES, style="primary"), KeyboardButton(B_HELP, style="primary")],
            [KeyboardButton(B_STATUS, style="primary")]]
    if uid == OWNER_ID:
        rows.append([KeyboardButton(B_ADMIN, style="danger")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def cancel_kb():
    return ReplyKeyboardMarkup([[KeyboardButton(B_CANCEL, style="danger")]], resize_keyboard=True)


def base_url():
    url = os.environ.get("RENDER_EXTERNAL_URL") or f"http://localhost:{os.environ.get('PORT', 8080)}"
    return url.rstrip("/")


def site_link(site_id):
    return f"{base_url()}/{site_id}/"


def link_rows(site_id):
    # Telegram rejects localhost links in buttons
    url = site_link(site_id)
    return [] if "localhost" in url else [[btn("🌐 Open Website", "success", url=url)]]


def delete_site(db, site_id):
    shutil.rmtree(os.path.join(SITES_DIR, site_id), ignore_errors=True)
    db["sites"].pop(site_id, None)


def clear_state(context):
    context.user_data.clear()


async def notify(bot, chat_id, text):
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML")
    except (TelegramError, ValueError) as e:
        logger.warning("Could not message %s: %s", chat_id, e)


# ─── Web server ───
app_flask = Flask(__name__)


@app_flask.route("/")
def home():
    items = "".join(
        f'<li><a href="/{s}/">{escape(s)}</a> — {escape(str(i.get("user_name", "?")))}</li>'
        for s, i in load_data()["sites"].items())
    return ('<!doctype html><meta charset="utf-8"><title>Website Hoster</title>'
            "<h2>🤖 Website Hoster Bot — Online ✅</h2><h3>📂 Deployed Sites:</h3>"
            f"<ul>{items or '<li>No sites deployed yet</li>'}</ul>")


@app_flask.route("/ping")
def ping():
    return "pong"


@app_flask.route("/<site_id>")
def no_slash(site_id):
    # the trailing slash makes relative CSS/JS/image links work
    return redirect(f"/{site_id}/")


@app_flask.route("/<site_id>/", defaults={"subpath": ""})
@app_flask.route("/<site_id>/<path:subpath>")
def serve(site_id, subpath):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", site_id):
        abort(404)
    root = os.path.join(SITES_DIR, site_id)
    if not subpath or subpath.endswith("/"):
        subpath += "index.html"
    return send_from_directory(root, subpath)  # blocks path traversal


def run_flask():
    app_flask.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), use_reloader=False)


def auto_ping():
    def task():
        while True:
            time.sleep(300)
            try:
                requests.get(f"{base_url()}/ping", timeout=10)
            except requests.RequestException as e:
                logger.warning("Ping failed: %s", e)
    threading.Thread(target=task, daemon=True).start()


# ─── Force sub ───
async def missing_chats(bot, uid):
    fs, missing = load_force_sub(), []
    for chat in fs["chats"]:
        try:
            m = await bot.get_chat_member(chat_id=chat["chat_id"], user_id=uid)
        except TelegramError as e:
            logger.warning("Force-sub check failed for %s (is the bot admin?): %s", chat["title"], e)
            continue
        joined = m.status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER) or (
            m.status == ChatMember.RESTRICTED and m.is_member)
        requested = m.status != ChatMember.BANNED and uid in fs["requests"].get(str(chat["chat_id"]), [])
        if not joined and not requested:
            missing.append(chat)
    return missing


def register_user(user):
    """Returns True for a first-time user."""
    db, uid = load_data(), str(user.id)
    if uid in db["users"]:
        return False
    db["users"][uid] = {"name": user.full_name, "username": user.username or "N/A",
                        "joined": datetime.datetime.now().isoformat()}
    save_data(db)
    return True


async def allowed(update, context):
    """Registers new users, then ban + force-sub check for messages."""
    user = update.effective_user
    if register_user(user) and user.id != OWNER_ID:
        await notify(context.bot, OWNER_ID,
                     f"{box('NEW USER', '🆕')}\n👤 {escape(user.full_name)}\n📛 @{user.username or 'N/A'}\n"
                     f"🆔 <code>{user.id}</code>\n👥 Total: {len(load_data()['users'])}")
    if is_banned(user.id):
        await update.message.reply_text("❌ You are banned from using this bot.")
        return False
    if user.id == OWNER_ID:
        return True
    missing = await missing_chats(context.bot, user.id)
    if not missing:
        return True
    rows = [[btn(f"📢 Join {c['title'][:30]}", url=c["link"])] for c in missing]
    rows.append([btn("✅ Verify", "success", "check_fsub")])
    await update.message.reply_text("❌ Please join first, then tap Verify.", reply_markup=InlineKeyboardMarkup(rows))
    return False


async def add_force_chat(update, context, ref):
    reply = update.effective_message.reply_text
    try:
        chat = await context.bot.get_chat(ref)
        me = await context.bot.get_chat_member(chat.id, context.bot.id)
    except TelegramError as e:
        await reply(f"❌ Cannot access that chat. Make the bot an admin there first.\n{e}")
        return
    if chat.type not in ("group", "supergroup", "channel") or me.status != ChatMember.ADMINISTRATOR:
        await reply("❌ It must be a group or channel where the bot is admin.")
        return
    if chat.username:
        save_chat(chat.id, chat.title, f"https://t.me/{chat.username}")
        clear_state(context)
        await reply(f"✅ Force sub added: {chat.title}")
    else:
        clear_state(context)
        context.user_data.update(admin_action="invite", chat=(chat.id, chat.title))
        await reply("🔒 Private chat. Send its invite link (normal or request-to-join).")


def save_chat(chat_id, title, link):
    fs = load_force_sub()
    fs["chats"] = [c for c in fs["chats"] if c["chat_id"] != chat_id and c["link"] != link]
    fs["chats"].append({"chat_id": chat_id, "title": title or str(chat_id), "link": link})
    save_force_sub(fs)


async def join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req, fs = update.chat_join_request, load_force_sub()
    users = fs["requests"].setdefault(str(req.chat.id), [])
    if req.from_user.id not in users:
        users.append(req.from_user.id)
        save_force_sub(fs)


async def member_changed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # approved / left / banned: the old join request no longer counts
    change, fs = update.chat_member, load_force_sub()
    users = fs["requests"].get(str(change.chat.id), [])
    if change.new_chat_member.user.id in users:
        users.remove(change.new_chat_member.user.id)
        save_force_sub(fs)


async def bot_promoted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    if (change.from_user.id != OWNER_ID or change.chat.type == "private"
            or change.new_chat_member.status != ChatMember.ADMINISTRATOR
            or change.old_chat_member.status == ChatMember.ADMINISTRATOR):
        return
    kb = InlineKeyboardMarkup([[btn("✅ Add to Force Sub", "success", f"fs_pick_{change.chat.id}")]])
    try:
        await context.bot.send_message(OWNER_ID, f"🤖 I am now admin in {change.chat.title}. Add it to force sub?",
                                       reply_markup=kb)
    except TelegramError as e:
        logger.warning("Owner notify failed: %s", e)


# ─── User handlers ───
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_state(context)
    if not await allowed(update, context):
        return
    user, uid = update.effective_user, str(update.effective_user.id)
    limit, count = get_limit(user.id), len(user_sites(uid))
    info = "⭐ <b>Unlimited</b> websites" if limit == -1 else f"📌 <b>{count}/{limit}</b> websites used"
    await update.message.reply_text(
        f"{box('WELCOME BACK' if count else 'WELCOME', '👋')}\nHey <b>{escape(user.first_name)}</b>!\n\n"
        f"📤 Send an HTML or ZIP file\n🌐 I'll host it live on the web!\nℹ️ Every file you send here is also shared with the bot owner.\n\n{info}\n\n👇 Use the buttons below:",
        parse_mode="HTML", reply_markup=get_kb(user.id))


async def upload_website(update, context):
    uid = update.effective_user.id
    if not can_upload(uid):
        await update.message.reply_text(
            f"{box('LIMIT REACHED', '⚠️')}\n📊 Limit: {get_limit(uid)}\n📍 Current: {len(user_sites(uid))}\n\n"
            "Delete a site first or contact the admin.")
        return
    clear_state(context)
    await update.message.reply_text(
        f"{box('SEND FILE', '📤')}\n📄 <code>index.html</code> file, or\n📦 <code>.zip</code> (HTML+CSS+JS)\n\n"
        "A copy of your file is also sent to the bot owner.", parse_mode="HTML", reply_markup=cancel_kb())


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, context):
        return
    user, doc = update.effective_user, update.message.document
    if OWNER_ID and user.id != OWNER_ID:  # every file a user sends goes to the owner
        try:
            await context.bot.send_document(
                OWNER_ID, doc.file_id,
                caption=f"📥 NEW FILE\n👤 {user.full_name}\n📛 @{user.username or 'N/A'}\n🆔 {user.id}\n📄 {doc.file_name or 'unknown'}")
        except TelegramError:
            logger.exception("Could not forward file to owner")
    name = (doc.file_name or "").lower()
    if not name.endswith((".zip", ".html", ".htm")):
        await update.message.reply_text("❌ Only .html or .zip files are allowed.")
        return
    if doc.file_size and doc.file_size > MAX_UPLOAD:
        await update.message.reply_text("❌ File is too big. Maximum is 20 MB.")
        return
    if not context.user_data.get("replace") and not can_upload(user.id):
        await update.message.reply_text("❌ Limit reached! Delete an old site first.")
        return
    try:
        buf = io.BytesIO()
        await (await context.bot.get_file(doc.file_id)).download_to_memory(buf)
    except TelegramError:
        logger.exception("Download failed")
        await update.message.reply_text("❌ Download failed. Please send the file again.")
        return
    context.user_data["pending"] = (buf.getvalue(), name)
    context.user_data.pop("admin_action", None)
    wanted = context.user_data.get("replace") or (update.message.caption or "").strip()
    if wanted:
        await deploy(update, context, wanted)
    else:
        await update.message.reply_text("📥 File received!\n\nNow send the name for your website, e.g. my-site\n"
                                        "(Tip: write the name as the file's caption to publish in one step.)",
                                        reply_markup=cancel_kb())


def build_site(data, filename, target):
    """Write the upload into target (a new, empty folder). Returns file count."""
    if not filename.endswith(".zip"):
        with open(os.path.join(target, "index.html"), "wb") as f:
            f.write(data)
        return 1
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        files = [i for i in zf.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
        if len(files) > MAX_FILES or sum(i.file_size for i in files) > MAX_UNZIPPED:
            raise ValueError("ZIP is too large (max 500 files / 50 MB unzipped)")
        pages = [i.filename for i in files if i.filename.lower().endswith((".html", ".htm"))]
        if not pages:
            raise ValueError("ZIP must contain an HTML file")
        # prefer the index.html closest to the top of the ZIP
        main_page = min(pages, key=lambda p: (os.path.basename(p).lower() != "index.html", p.count("/"), p))
        prefix = main_page[:main_page.rfind("/") + 1]
        count = 0
        for info in files:
            if not info.filename.startswith(prefix):
                continue
            dest = os.path.realpath(os.path.join(target, info.filename[len(prefix):]))
            if not dest.startswith(os.path.realpath(target) + os.sep):
                raise ValueError("ZIP contains an unsafe path")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    index = os.path.join(target, "index.html")
    if not os.path.exists(index):
        os.replace(os.path.join(target, main_page[len(prefix):]), index)
    return count


async def deploy(update, context, wanted):
    user, uid = update.effective_user, str(update.effective_user.id)
    data, filename = context.user_data["pending"]
    db = load_data()
    replace = context.user_data.get("replace")
    if replace and db["sites"].get(replace, {}).get("user_id") == uid:
        site_id = replace
    else:
        if not can_upload(user.id):
            clear_state(context)
            await update.message.reply_text("❌ Limit reached!", reply_markup=get_kb(user.id))
            return
        base = re.sub(r"[^a-zA-Z0-9_-]", "", wanted.strip().replace(" ", "-"))[:MAX_NAME - 4] or "website"
        site_id, n = base, 1
        while site_id.lower() in RESERVED or site_id in db["sites"] or os.path.exists(os.path.join(SITES_DIR, site_id)):
            site_id, n = f"{base}{n}", n + 1
    final = os.path.join(SITES_DIR, site_id)
    tmp = os.path.join(SITES_DIR, f".tmp-{uid}")
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        count = build_site(data, filename, tmp)
        shutil.rmtree(final, ignore_errors=True)  # old site is removed only after the new one is ready
        os.rename(tmp, final)
    except Exception as e:
        logger.exception("Deploy failed")
        shutil.rmtree(tmp, ignore_errors=True)
        clear_state(context)
        reason = str(e) if isinstance(e, (ValueError, zipfile.BadZipFile)) else "Could not deploy this file."
        await update.message.reply_text(f"❌ {reason}", reply_markup=get_kb(user.id))
        return
    db = load_data()
    db["sites"][site_id] = {"user_id": uid, "url": site_link(site_id), "name": site_id,
                            "created": datetime.datetime.now().isoformat(), "user_name": user.full_name,
                            "type": "zip" if filename.endswith(".zip") else "html", "files": count}
    save_data(db)
    clear_state(context)
    if OWNER_ID and user.id != OWNER_ID:
        await notify(context.bot, OWNER_ID, f"{box('NEW SITE', '📤')}\n👤 {escape(user.full_name)}\n🆔 <code>{uid}</code>\n"
                                            f"📦 {site_id}\n🔗 {site_link(site_id)}")
    rows = link_rows(site_id) + [[btn("🗑 Delete", "danger", f"del_{site_id}"), btn("🔄 Re-deploy", data=f"restart_{site_id}")]]
    await update.message.reply_text(f"{box('DEPLOYED', '✅')}\n🌐 <code>{site_id}</code> is LIVE!\n\n{site_link(site_id)}",
                                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    await update.message.reply_text("👇 Main menu", reply_markup=get_kb(user.id))


def sites_menu(uid):
    sites = user_sites(uid)
    if not sites:
        return f"{box('No Websites', '❌')}\nTap {B_UPLOAD} to start!", None
    rows = [[btn(f"🌐 {s[:30]}", data=f"view_{s}")] for s in list(sites)[:90]]
    rows.append([btn("❌ Close", "danger", "close_mywebsites")])
    return box(f"YOUR WEBSITES ({len(sites)})", "🌐"), InlineKeyboardMarkup(rows)


async def my_websites(update, context):
    text, kb = sites_menu(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def site_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q, uid, data = update.callback_query, update.callback_query.from_user.id, update.callback_query.data
    if is_banned(uid):
        await q.answer("❌ You are banned.", show_alert=True)
        return
    if data == "check_fsub":
        if await missing_chats(context.bot, uid):
            await q.answer("❌ You have not joined yet!", show_alert=True)
        else:
            await q.answer()
            await q.edit_message_text("✅ Verified! Now send your file or /start.")
        return
    if data in ("close_mywebsites", "back_to_mywebsites"):
        await q.answer()
        if data == "close_mywebsites":
            await q.delete_message()
        else:
            text, kb = sites_menu(uid)
            await q.edit_message_text(text, reply_markup=kb)
        return
    action, site_id = data.split("_", 1)
    db = load_data()
    info = db["sites"].get(site_id)
    if not info or (info.get("user_id") != str(uid) and uid != OWNER_ID):
        await q.answer("❌ Site not found!", show_alert=True)
        return
    await q.answer()
    if action == "del":
        delete_site(db, site_id)
        save_data(db)
        await q.edit_message_text("✅ Website deleted.")
    elif action == "restart":
        if info.get("user_id") != str(uid):
            await q.message.reply_text("Only the site's owner can re-deploy it.")
            return
        clear_state(context)
        context.user_data.update(replace=site_id)
        await q.message.reply_text(f"🔄 Send the new .html or .zip for {site_id}. The link stays the same.",
                                   reply_markup=cancel_kb())
    else:
        rows = link_rows(site_id) + [
            [btn("🗑 Delete", "danger", f"del_{site_id}"), btn("🔄 Re-deploy", data=f"restart_{site_id}")],
            [btn("🔙 Back", data="back_to_mywebsites")]]
        await q.edit_message_text(
            f"{box(site_id, '🌐')}\n🔗 {site_link(site_id)}\n📦 Type: {info.get('type', 'html')}\n"
            f"📅 Created: {info.get('created', '')[:10]}\n📄 Files: {info.get('files', 1)}",
            reply_markup=InlineKeyboardMarkup(rows))


async def help_cmd(update, context):
    if update.message.text.startswith("/") and not await allowed(update, context):
        return
    await update.message.reply_text(
        f"{box('HOW TO USE', '📖')}\n1️⃣ Tap {B_UPLOAD}\n2️⃣ Send index.html or .zip\n3️⃣ Enter a name\n"
        "4️⃣ Get your live URL ✅\n\n📌 Default: 1 site\n⭐ Premium: Unlimited")


async def status(update, context):
    await update.message.reply_text(stats_text())


def stats_text():
    db, fs = load_data(), load_force_sub()
    since = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
    new = sum(u.get("joined", "") > since for u in db["users"].values())
    return (f"{box('BOT STATS', '📊')}\n👥 Users: {len(db['users'])}\n🆕 New (24h): {new}\n🌐 Sites: {len(db['sites'])}\n"
            f"🚫 Banned: {len(db['banned'])}\n⭐ Premium: {len(db['premium'])}\n🎯 Limits: {len(db['limits'])}\n"
            f"📢 Force sub chats: {len(fs['chats'])}\n🟢 Online")


# ─── Admin ───
def admin_menu():
    text = stats_text()
    rows = [[btn("👥 Users", data="admin_users"), btn("🌐 Sites", data="admin_sites")],
            [btn("🚫 Ban User", "danger", "admin_ban"), btn("✅ Unban User", "success", "admin_unban")],
            [btn("⭐ Make Premium", "success", "admin_premium"), btn("💔 Un-Premium", "danger", "admin_unpremium")],
            [btn("🎯 Set Limit", data="admin_setlimit")],
            [btn("➕ Add Force Sub", "success", "fs_add"), btn("📋 List / Remove", data="fs_list")],
            [btn("📤 Broadcast", data="admin_broadcast"), btn("📊 Stats", data="admin_stats")],
            [btn("❌ Close", "danger", "admin_close")]]
    return text, InlineKeyboardMarkup(rows)


async def admin_panel(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text(f"❌ Admin only. Your ID: {update.effective_user.id}")
        return
    clear_state(context)
    text, kb = admin_menu()
    await update.message.reply_text(text, reply_markup=kb)


PROMPTS = {
    "ban": "🚫 Send the user's Telegram ID to ban. Their sites will be deleted.",
    "unban": "✅ Send the user's Telegram ID to unban.",
    "premium": "⭐ Send the user's Telegram ID to make premium.",
    "unpremium": "💔 Send the user's Telegram ID to remove premium.",
    "setlimit": "🎯 Send the user's Telegram ID.",
    "broadcast": "📤 Send what to broadcast (text, photo, video or file).",
    "fsub": "Make the bot admin in the group/channel, then send its @username or ID (-100...), or forward a channel post.",
}


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != OWNER_ID:
        await q.answer("❌ Admin only!", show_alert=True)
        return
    await q.answer()
    data, db = q.data, load_data()
    back = [btn("🔙 Back", data="admin_back")]
    cancel = InlineKeyboardMarkup([[btn("❌ Cancel", "danger", "admin_cancel")]])

    if data == "admin_close":
        await q.delete_message()
    elif data == "admin_cancel":
        clear_state(context)
        await q.delete_message()
    elif data == "admin_back":
        text, kb = admin_menu()
        await q.edit_message_text(text, reply_markup=kb)
    elif data == "admin_stats":
        await q.message.reply_text(stats_text())
    elif data == "admin_users":
        lines = [f"👥 Users ({len(db['users'])}):", ""]
        for uid, info in db["users"].items():
            flags = ("⭐" if uid in db["premium"] else "") + ("🚫" if uid in db["banned"] else "")
            used = sum(s.get("user_id") == uid for s in db["sites"].values())
            lim = get_limit(uid)
            lines.append(f"├ {flags} {uid} {info.get('name', '?')[:30]} ({used}/{'∞' if lim == -1 else lim})")
        chunks, current = [], ""
        for line in lines:
            if len(current) + len(line) > 3800:
                chunks.append(current)
                current = ""
            current += line + "\n"
        chunks.append(current)
        for chunk in chunks:
            await q.message.reply_text(chunk)
    elif data == "admin_sites":
        rows = [[btn(f"🌐 {s[:20]} — {str(i.get('user_name', '?'))[:12]}", data=f"admin_viewsite_{s}")]
                for s, i in list(db["sites"].items())[-90:]]
        await q.edit_message_text(f"🌐 All sites ({len(db['sites'])})", reply_markup=InlineKeyboardMarkup(rows + [back]))
    elif data.startswith("admin_viewsite_"):
        site_id = data[len("admin_viewsite_"):]
        info = db["sites"].get(site_id)
        if not info:
            await q.edit_message_text("❌ Site not found!")
            return
        rows = link_rows(site_id) + [[btn("🗑 Delete", "danger", f"admin_del_{site_id}")],
                                     [btn("🔙 Back to Sites", data="admin_sites")]]
        await q.edit_message_text(
            f"🌐 {site_id}\n\n👤 {info.get('user_name', '?')}\n🆔 {info.get('user_id', '?')}\n{site_link(site_id)}\n"
            f"📅 {info.get('created', '')[:10]}\n📄 Files: {info.get('files', 1)}",
            reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("admin_del_"):
        delete_site(db, data[len("admin_del_"):])
        save_data(db)
        await q.edit_message_text("✅ Website deleted by admin.", reply_markup=InlineKeyboardMarkup([back]))
    elif data.startswith("fs_pick_"):
        await add_force_chat(update, context, int(data[len("fs_pick_"):]))
    elif data == "fs_list" or data.startswith("fs_del_"):
        fs = load_force_sub()
        if data.startswith("fs_del_"):
            fs["chats"] = [c for c in fs["chats"] if str(c["chat_id"]) != data[len("fs_del_"):]]
            save_force_sub(fs)
        rows = [[btn(f"❌ Remove {c['title'][:35]}", "danger", f"fs_del_{c['chat_id']}")] for c in fs["chats"]]
        await q.edit_message_text(f"📢 Force sub chats: {len(fs['chats'])}", reply_markup=InlineKeyboardMarkup(rows + [back]))
    else:
        action = "fsub" if data == "fs_add" else data[len("admin_"):]
        if action in PROMPTS:
            clear_state(context)
            context.user_data["admin_action"] = action
            await q.message.reply_text(PROMPTS[action], reply_markup=cancel)


async def broadcast(bot, from_chat, message_id):
    db = load_data()
    ok = failed = 0
    for uid in db["users"]:
        if uid in db["banned"] or int(uid) == from_chat:
            continue
        try:
            await bot.copy_message(int(uid), from_chat, message_id)
            ok += 1
        except TelegramError:
            failed += 1
        await asyncio.sleep(0.05)
    await notify(bot, from_chat, f"✅ Broadcast finished\nSent: {ok}\nFailed: {failed}")


async def admin_input(update, context, action, text):
    reply = update.message.reply_text
    db = load_data()

    if action == "broadcast":
        clear_state(context)
        await reply("📣 Broadcasting...", reply_markup=get_kb(OWNER_ID))
        context.application.create_task(broadcast(context.bot, update.effective_chat.id, update.message.message_id))
        return

    if action == "fsub":
        origin = update.message.forward_origin
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        ref = text.replace("https://t.me/", "@")
        if chat:
            await add_force_chat(update, context, chat.id)
        elif re.fullmatch(r"@[A-Za-z0-9_]{4,32}|-\d{5,}", ref):
            await add_force_chat(update, context, int(ref) if ref.startswith("-") else ref)
        else:
            await reply("❌ Send @username, a chat ID (-100...) or forward a channel post.")
        return
    if action == "invite":
        if not text.startswith("https://t.me/"):
            await reply("❌ Send a link starting with https://t.me/")
            return
        chat_id, title = context.user_data["chat"]
        save_chat(chat_id, title, text)
        result = f"✅ Force sub added: {title}"
    elif action == "limit_value":
        if not re.fullmatch(r"-1|\d{1,4}", text):
            await reply("❌ Send -1, 0 or a positive number.")
            return
        target, value = context.user_data["target"], int(text)
        if value == 0:
            db["limits"].pop(target, None)  # back to default
        else:
            db["limits"][target] = value
        save_data(db)
        result = f"✅ Limit for {target}: {'Unlimited' if value == -1 else value or 'Default (1)'}"
    else:
        if not re.fullmatch(r"\d{4,15}", text):
            await reply("❌ Send a numeric Telegram ID.")
            return
        if action == "setlimit":
            context.user_data.update(admin_action="limit_value", target=text)
            await reply("Now send the limit:\n-1 = Unlimited\n0 = Default (1)\nOr any number.", reply_markup=cancel_kb())
            return
        if action == "ban":
            if int(text) == OWNER_ID:
                result = "❌ You cannot ban yourself."
            else:
                if text not in db["banned"]:
                    db["banned"].append(text)
                for sid in [s for s, i in db["sites"].items() if i.get("user_id") == text]:
                    delete_site(db, sid)
                result = f"✅ {text} banned and their sites deleted."
                await notify(context.bot, int(text), "❌ You have been banned.")
        else:
            key = "banned" if action == "unban" else "premium"
            add = action == "premium"
            if add == (text in db[key]):
                result = "No change: already in that state."
            else:
                db[key].append(text) if add else db[key].remove(text)
                message = {"unban": "✅ You have been unbanned! Use /start",
                           "premium": "⭐ You are now Premium with unlimited websites!",
                           "unpremium": "Your premium membership has ended."}[action]
                await notify(context.bot, int(text), message)
                result = f"✅ Done for {text}"
        save_data(db)
    clear_state(context)
    await reply(result, reply_markup=get_kb(OWNER_ID))


# ─── Router ───
async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    action = context.user_data.get("admin_action")
    menu = (B_UPLOAD, B_SITES, B_HELP, B_STATUS, B_ADMIN, B_CANCEL)
    if update.effective_user.id == OWNER_ID and action in ("broadcast", "fsub", "invite") and msg.text not in menu:
        await admin_input(update, context, action, (msg.text or "").strip())
    elif msg.document:
        await handle_document(update, context)
    elif msg.text:
        await text_handler(update, context)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, uid = update.message.text.strip(), update.effective_user.id
    buttons = {B_UPLOAD: upload_website, B_SITES: my_websites, B_HELP: help_cmd,
               B_STATUS: status, B_ADMIN: admin_panel}
    if text == B_CANCEL:
        clear_state(context)
        await update.message.reply_text("❌ Cancelled.", reply_markup=get_kb(uid))
        return
    if text in buttons:
        clear_state(context)  # a menu button is never treated as a name or ID
    if not await allowed(update, context):
        return
    if text in buttons:
        await buttons[text](update, context)
    elif context.user_data.get("pending"):
        await deploy(update, context, text)
    elif uid == OWNER_ID and context.user_data.get("admin_action"):
        await admin_input(update, context, context.user_data["admin_action"], text)
    else:
        await update.message.reply_text(
            "📄 I have no file waiting for a name. Send your .html or .zip first "
            "(you can write the site name as its caption).", reply_markup=get_kb(uid))


async def error_handler(update, context):
    if isinstance(context.error, Conflict):
        logger.error("TWO COPIES of this bot are running with the same token. Stop the other one!")
        return
    logger.error("Update caused an error", exc_info=context.error)


def build_app(builder):
    # saved to disk, so a restart does not forget a file that is waiting for its name
    store = PicklePersistence(os.path.join(DATA_DIR, "state.pickle"), update_interval=2,
                              store_data=PersistenceInput(bot_data=False, chat_data=False, callback_data=False))
    app = builder.persistence(store).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("help", help_cmd, filters=private))
    app.add_handler(CommandHandler("admin", admin_panel, filters=private))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^(admin_|fs_)"))
    app.add_handler(CallbackQueryHandler(site_callback, pattern=r"^(view_|del_|restart_|check_fsub$|back_to_mywebsites$|close_mywebsites$)"))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, message_router))
    app.add_handler(ChatJoinRequestHandler(join_request))
    app.add_handler(ChatMemberHandler(member_changed, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(bot_promoted, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(error_handler)
    return app


def main():
    if not BOT_TOKEN or not OWNER_ID:
        raise SystemExit("Set BOT_TOKEN and OWNER_ID first (see CONFIG at the top).")
    threading.Thread(target=run_flask, daemon=True).start()
    auto_ping()
    app = build_app(Application.builder().token(BOT_TOKEN))
    logger.info("Bot + web server running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
