import asyncio, datetime, io, json, logging, os, re, shutil, threading, time, zipfile
from html import escape

import requests
from flask import Flask, abort, redirect, send_from_directory
from telegram import ChatMember, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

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
    return read_json(FORCE_SUB_FILE, {"channel": None, "enabled": True})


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
async def is_member(bot, channel, user_id):
    member = await bot.get_chat_member(chat_id=f"@{channel}", user_id=user_id)
    if member.status == ChatMember.RESTRICTED:
        return member.is_member
    return member.status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER)


async def allowed(update, context):
    """Ban + force-sub check for messages."""
    uid = update.effective_user.id
    if is_banned(uid):
        await update.message.reply_text("❌ You are banned from using this bot.")
        return False
    fs = load_force_sub()
    channel = fs.get("channel")
    if not channel or not fs.get("enabled", True) or uid == OWNER_ID:
        return True
    try:
        if await is_member(context.bot, channel, uid):
            return True
    except TelegramError as e:
        logger.warning("Force-sub check failed (is the bot admin?): %s", e)
        return True
    kb = InlineKeyboardMarkup([[btn("🔗 Join Channel", url=f"https://t.me/{channel}")],
                               [btn("✅ Joined", "success", "check_fsub")]])
    await update.message.reply_text(f"❌ Join required!\n\nPlease join @{channel} to use the bot.", reply_markup=kb)
    return False


# ─── User handlers ───
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_state(context)
    if not await allowed(update, context):
        return
    user, uid = update.effective_user, str(update.effective_user.id)
    db = load_data()
    if uid not in db["users"]:
        db["users"][uid] = {"name": user.full_name, "username": user.username or "N/A",
                            "joined": datetime.datetime.now().isoformat()}
        save_data(db)
        if OWNER_ID and user.id != OWNER_ID:
            await notify(context.bot, OWNER_ID,
                         f"{box('NEW USER', '🆕')}\n👤 {escape(user.full_name)}\n📛 @{user.username or 'N/A'}\n"
                         f"🆔 <code>{uid}</code>\n👥 Total: {len(db['users'])}")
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
    context.user_data["awaiting_file"] = True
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
    if not context.user_data.get("awaiting_file"):
        await update.message.reply_text(f"First tap {B_UPLOAD}!", reply_markup=get_kb(user.id))
        return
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
    context.user_data["awaiting_file"] = False
    if context.user_data.get("replace"):
        await deploy(update, context, context.user_data["replace"])
    else:
        await update.message.reply_text("📥 File received!\n\nNow send the name for your website, e.g. my-site",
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
        channel = load_force_sub().get("channel")
        try:
            ok = not channel or await is_member(context.bot, channel, uid)
        except TelegramError:
            await q.answer("❌ Could not verify.", show_alert=True)
            return
        if ok:
            await q.answer()
            await q.edit_message_text("✅ Thanks! Send /start to continue.")
        else:
            await q.answer("❌ Not joined yet!", show_alert=True)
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
        context.user_data.update(awaiting_file=True, replace=site_id)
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
    db, fs = load_data(), load_force_sub()
    on = fs.get("channel") and fs.get("enabled", True)
    await update.message.reply_text(
        f"{box('BOT STATUS', '📊')}\n👥 Users: {len(db['users'])}\n🌐 Sites: {len(db['sites'])}\n"
        f"🚫 Banned: {len(db['banned'])}\n⭐ Premium: {len(db['premium'])}\n🎯 Limits: {len(db['limits'])}\n"
        f"📢 Force Sub: {'✅ @' + fs['channel'] if on else '❌ Off'}\n🟢 Online")


# ─── Admin ───
def admin_menu():
    db, fs = load_data(), load_force_sub()
    text = (f"{box('ADMIN PANEL', '👑')}\n👥 Users: {len(db['users'])}\n🌐 Sites: {len(db['sites'])}\n"
            f"🚫 Banned: {len(db['banned'])}\n⭐ Premium: {len(db['premium'])}\n"
            f"📢 Force Sub: {'@' + fs['channel'] if fs.get('channel') else 'Off'}")
    rows = [[btn("👥 Users", data="admin_users"), btn("🌐 Sites", data="admin_sites")],
            [btn("🚫 Ban User", "danger", "admin_ban"), btn("✅ Unban User", "success", "admin_unban")],
            [btn("⭐ Make Premium", "success", "admin_premium"), btn("💔 Un-Premium", "danger", "admin_unpremium")],
            [btn("🎯 Set Limit", data="admin_setlimit")],
            [btn("📢 Force Sub Setup", data="admin_fsub")],
            [btn("📤 Broadcast", data="admin_broadcast"), btn("📊 Full Stats", data="admin_fullstats")],
            [btn("❌ Close", "danger", "admin_close")]]
    return text, InlineKeyboardMarkup(rows)


async def admin_panel(update, context):
    if update.effective_user.id == OWNER_ID:
        text, kb = admin_menu()
        await update.message.reply_text(text, reply_markup=kb)


PROMPTS = {
    "ban": "🚫 Send the user's Telegram ID to ban. Their sites will be deleted.",
    "unban": "✅ Send the user's Telegram ID to unban.",
    "premium": "⭐ Send the user's Telegram ID to make premium.",
    "unpremium": "💔 Send the user's Telegram ID to remove premium.",
    "setlimit": "🎯 Send the user's Telegram ID.",
    "broadcast": "📤 Send the message to broadcast to all users.",
    "fsub": "📢 Send the channel username, e.g. @my_channel",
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
    elif data in ("admin_users", "admin_fullstats"):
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
    elif data == "admin_fsub":
        channel = load_force_sub().get("channel")
        rows = [[btn("📢 Set Channel", data="fsub_set")], [btn("🗑 Remove Channel", "danger", "fsub_remove")], back]
        await q.edit_message_text(f"📢 Force Sub\n\nCurrent: {'@' + channel if channel else 'Not set'}\n\n"
                                  "The bot must be an admin in the channel.", reply_markup=InlineKeyboardMarkup(rows))
    elif data == "fsub_remove":
        write_json(FORCE_SUB_FILE, {"channel": None, "enabled": True})
        await q.edit_message_text("✅ Force sub channel removed.", reply_markup=InlineKeyboardMarkup([back]))
    else:
        action = "fsub" if data == "fsub_set" else data[len("admin_"):]
        if action in PROMPTS:
            clear_state(context)
            context.user_data["admin_action"] = action
            await q.edit_message_text(PROMPTS[action], reply_markup=cancel)


async def admin_input(update, context, action, text):
    reply = update.message.reply_text
    db = load_data()

    if action == "broadcast":
        clear_state(context)
        ok = failed = 0
        await reply(f"📤 Broadcasting to {len(db['users'])} users...")
        for uid in db["users"]:
            if uid in db["banned"]:
                continue
            try:
                await context.bot.send_message(int(uid), f"📢 Broadcast:\n\n{text}")
                ok += 1
            except TelegramError:
                failed += 1
            await asyncio.sleep(0.05)
        await reply(f"✅ Sent: {ok} | ❌ Failed: {failed}", reply_markup=get_kb(OWNER_ID))
        return

    if action == "fsub":
        channel = text.replace("https://t.me/", "").lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", channel):
            await reply("❌ Invalid channel username. Try again.")
            return
        write_json(FORCE_SUB_FILE, {"channel": channel, "enabled": True})
        result = f"✅ Force sub set: @{channel}\nMake sure the bot is an admin there."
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


# ─── Text router ───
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
        await update.message.reply_text("👇 Use the buttons below!", reply_markup=get_kb(uid))


async def error_handler(update, context):
    logger.error("Update caused an error", exc_info=context.error)


def main():
    if not BOT_TOKEN or not OWNER_ID:
        raise SystemExit("Set BOT_TOKEN and OWNER_ID first (see CONFIG at the top).")
    threading.Thread(target=run_flask, daemon=True).start()
    auto_ping()
    app = Application.builder().token(BOT_TOKEN).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("help", help_cmd, filters=private))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^(admin_|fsub_)"))
    app.add_handler(CallbackQueryHandler(site_callback, pattern=r"^(view_|del_|restart_|check_fsub$|back_to_mywebsites$|close_mywebsites$)"))
    app.add_handler(MessageHandler(filters.Document.ALL & private, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, text_handler))
    app.add_error_handler(error_handler)
    logger.info("Bot + web server running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
