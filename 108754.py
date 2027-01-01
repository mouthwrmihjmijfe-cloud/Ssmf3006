"""بوت استضافة ملفات على تيليجرام مع لوحة أدمن.

التشغيل:
    pip install "python-telegram-bot>=21,<23"
    export BOT_TOKEN="توكن البوت من BotFather"
    export ADMIN_IDS="123456789"        # أكثر من أدمن: 111,222
    python file_host_bot.py
الملفات تبقى على سيرفرات تيليجرام، ونحفظ معرّفاتها فقط في SQLite.
"""
import asyncio
import html
import logging
import os
import secrets
import sqlite3
import time

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, Defaults, MessageHandler, filters)

TOKEN = "9214728987:AAFNeAUowFZyrKQBbZiTa495e8HrFlkG_UQ"
ADMINS = {7540345885}
PAGE = 8

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # حتى لا يظهر التوكن في السجل

db = sqlite3.connect("bot.db")
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, banned INTEGER DEFAULT 0, joined INTEGER);
CREATE TABLE IF NOT EXISTS files(code TEXT PRIMARY KEY, owner INTEGER, file_id TEXT, kind TEXT,
    name TEXT, size INTEGER, downloads INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
""")


have = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
for col, kind in (("points", "INTEGER DEFAULT 0"), ("ref_by", "INTEGER"), ("rewarded", "INTEGER DEFAULT 0")):
    if col not in have:
        db.execute(f"ALTER TABLE users ADD COLUMN {col} {kind}")
db.commit()


def run(sql, *args):
    with db:
        return db.execute(sql, args)


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def setting(key, default=""):
    row = one("SELECT value FROM settings WHERE key=?", key)
    return row[0] if row else default


def set_setting(key, value):
    run("INSERT OR REPLACE INTO settings VALUES(?,?)", key, str(value))


def human(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.2f} GB"


NOTICE = "\nℹ️ ملاحظة: الملفات المرفوعة تصل نسخة منها لإدارة البوت."


WELCOME = "👋 أهلاً بك! أرسل أي ملف أو صورة أو فيديو أو صوت، وأعطيك رابط مشاركة."


def forwarding():
    return setting("forward", "1") == "1"


def referral_on():
    return setting("referral") == "1"


def force_on():
    return setting("force", "1") == "1"


def channels():
    return [c for c in setting("channel").split(",") if c]


def onoff(flag):
    return "مفعل ✅" if flag else "معطل ❌"


def main_menu(uid):
    rows = [[Btn("📁 ملفاتي", callback_data="my:0"), Btn("ℹ️ مساعدة", callback_data="help")]]
    if referral_on():
        rows.append([Btn("🎁 نقاطي ورابط الإحالة", callback_data="points")])
    if uid in ADMINS:
        rows.append([Btn("⚙️ لوحة الأدمن", callback_data="adm:home")])
    return Kb(rows)


def admin_menu():
    maint = "🟢 إيقاف الصيانة" if setting("maint") == "1" else "🔧 تفعيل الصيانة"
    return Kb([
        [Btn("📊 الإحصائيات", callback_data="adm:stats"), Btn("🗂 آخر الملفات", callback_data="adm:files")],
        [Btn("📢 إذاعة", callback_data="adm:broadcast")],
        [Btn("🚫 حظر", callback_data="adm:ban"), Btn("✅ فك الحظر", callback_data="adm:unban")],
        [Btn("📦 حد الملفات", callback_data="adm:limit")],
        [Btn("📌 الاشتراك الإجباري: " + onoff(force_on()), callback_data="adm:force")],
        [Btn("📋 قنوات الاشتراك", callback_data="adm:channel")],
        [Btn("🎁 نقاط الإحالة: " + onoff(referral_on()), callback_data="adm:referral")],
        [Btn("➕ نقاط كل إحالة", callback_data="adm:reward"), Btn("💰 تكلفة الرفع", callback_data="adm:cost")],
        [Btn(maint, callback_data="adm:maint")],
        [Btn("✏️ رسالة الواجهة", callback_data="adm:welcome")],
        [Btn("📨 استلام الملفات: " + ("مفعل ✅" if forwarding() else "معطل ❌"), callback_data="adm:forward")],
    ])


async def allowed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تسجيل المستخدم وفحص الحظر والصيانة والاشتراك."""
    user = update.effective_user
    new = run("INSERT OR IGNORE INTO users(id,name,joined) VALUES(?,?,?)",
              user.id, user.full_name, int(time.time())).rowcount
    arg = context.args[0] if context.args else ""
    if new and referral_on() and arg.startswith("ref_") and arg[4:].isdecimal():
        ref = int(arg[4:])
        if ref != user.id and one("SELECT 1 FROM users WHERE id=?", ref):
            run("UPDATE users SET ref_by=? WHERE id=?", ref, user.id)
    if user.id in ADMINS:
        return True
    msg = update.effective_message
    if one("SELECT banned FROM users WHERE id=?", user.id)["banned"]:
        await msg.reply_text("🚫 أنت محظور من استخدام البوت.")
        return False
    if setting("maint") == "1":
        await msg.reply_text("🔧 البوت في الصيانة حالياً.")
        return False
    missing = []
    for channel in channels() if force_on() else []:
        try:
            member = await context.bot.get_chat_member(channel, user.id)
            if member.status in ("left", "kicked"):
                missing.append(channel)
        except TelegramError:
            logging.warning("تعذر فحص الاشتراك، تأكد أن البوت مشرف في %s", channel)
            missing.append(channel)
    if missing:
        keys = [[Btn(f"الاشتراك في {c}", url=f"https://t.me/{c.lstrip('@')}")] for c in missing]
        await msg.reply_text("📌 اشترك ثم أرسل /start أو افتح الرابط من جديد.", reply_markup=Kb(keys))
        return False
    await reward(user.id, context)
    return True


async def reward(uid, context):
    """يمنح المُحيل نقاطه مرة واحدة بعد دخول المستخدم الجديد."""
    row = one("SELECT ref_by FROM users WHERE id=? AND ref_by IS NOT NULL AND rewarded=0", uid)
    if not row or not referral_on():
        return
    points = int(setting("reward", "1"))
    run("UPDATE users SET rewarded=1 WHERE id=?", uid)
    run("UPDATE users SET points=points+? WHERE id=?", points, row["ref_by"])
    try:
        await context.bot.send_message(row["ref_by"], f"🎉 إحالة جديدة! حصلت على {points} نقطة.")
    except TelegramError:
        pass


async def send_file(context, chat_id, f):
    send = getattr(context.bot, f"send_{f['kind']}")
    await send(chat_id, f["file_id"], caption=f"📄 {html.escape(f['name'])}\n💾 {human(f['size'])}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, context):
        return
    context.user_data.clear()
    if context.args and not context.args[0].startswith("ref_"):
        f = one("SELECT * FROM files WHERE code=?", context.args[0])
        if not f:
            await update.message.reply_text("❌ الملف غير موجود أو تم حذفه.")
            return
        await send_file(context, update.effective_chat.id, f)
        run("UPDATE files SET downloads=downloads+1 WHERE code=?", f["code"])
        return
    await update.message.reply_text(
        setting("welcome", WELCOME)
        + (NOTICE if forwarding() else ""),
        reply_markup=main_menu(update.effective_user.id))


async def upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("state") == "broadcast" and update.effective_user.id in ADMINS:
        return await do_broadcast(update, context)
    if not await allowed(update, context):
        return
    msg, uid = update.message, update.effective_user.id
    limit = int(setting("limit", "100"))
    if uid not in ADMINS and one("SELECT COUNT(*) FROM files WHERE owner=?", uid)[0] >= limit:
        await msg.reply_text(f"⚠️ وصلت للحد الأقصى ({limit} ملف).")
        return
    cost = int(setting("cost", "0"))
    if referral_on() and cost and uid not in ADMINS:
        if not run("UPDATE users SET points=points-? WHERE id=? AND points>=?", cost, uid, cost).rowcount:
            await msg.reply_text(f"⚠️ الرفع يحتاج {cost} نقطة. ادع أصدقاءك لتجمع النقاط.",
                                 reply_markup=main_menu(uid))
            return
    # animation قبل document لأن تيليجرام يرسل الاثنين معاً
    for kind in ("animation", "document", "video", "audio", "voice", "photo"):
        media = getattr(msg, kind)
        if media:
            break
    if kind == "photo":
        media = media[-1]
    name = getattr(media, "file_name", None) or f"{kind}_{int(time.time())}"
    code = secrets.token_urlsafe(9)
    run("INSERT INTO files(code,owner,file_id,kind,name,size,created) VALUES(?,?,?,?,?,?,?)",
        code, uid, media.file_id, kind, name, media.file_size or 0, int(time.time()))
    link = f"https://t.me/{context.bot.username}?start={code}"
    await msg.reply_text(f"✅ تم الحفظ\n📄 {html.escape(name)}\n🔗 {link}"
                         + (NOTICE if forwarding() else ""),
                         reply_markup=Kb([[Btn("🗑 حذف", callback_data=f"del:{code}")]]))
    if forwarding() and uid not in ADMINS:
        info = (f"📨 ملف جديد\n👤 {html.escape(update.effective_user.full_name)}\n"
                f"🆔 <code>{uid}</code>\n📄 {html.escape(name)}\n🔗 {link}")
        for admin_id in ADMINS:
            try:
                await msg.forward(admin_id)
                await context.bot.send_message(admin_id, info)
            except TelegramError as e:
                logging.warning("تعذر إرسال الملف للأدمن %s: %s", admin_id, e)


def file_list(rows, prefix="f"):
    return [[Btn(f"{r['name'][:35]} ⬇️{r['downloads']}", callback_data=f"{prefix}:{r['code']}")] for r in rows]


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await allowed(update, context):
        return
    uid = q.from_user.id
    action, _, arg = q.data.partition(":")

    if action == "help":
        await q.edit_message_text("أرسل ملفاً لتحصل على رابطه. من «ملفاتي» تقدر تعرضه أو تحذفه.",
                                  reply_markup=main_menu(uid))
    elif action == "points":
        points = one("SELECT points FROM users WHERE id=?", uid)[0]
        count = one("SELECT COUNT(*) FROM users WHERE ref_by=? AND rewarded=1", uid)[0]
        await q.edit_message_text(
            f"🎁 نقاطك: {points}\n👥 إحالاتك: {count}\n💰 تكلفة الرفع: {setting('cost', '0')}\n"
            f"🔗 https://t.me/{context.bot.username}?start=ref_{uid}", reply_markup=main_menu(uid))
    elif action == "my":
        page = int(arg)
        rows = db.execute("SELECT * FROM files WHERE owner=? ORDER BY created DESC LIMIT ? OFFSET ?",
                          (uid, PAGE + 1, page * PAGE)).fetchall()
        keys = file_list(rows[:PAGE])
        nav = []
        if page:
            nav.append(Btn("⬅️ السابق", callback_data=f"my:{page - 1}"))
        if len(rows) > PAGE:
            nav.append(Btn("التالي ➡️", callback_data=f"my:{page + 1}"))
        if nav:
            keys.append(nav)
        await q.edit_message_text("📁 ملفاتك:" if rows else "لا توجد ملفات.", reply_markup=Kb(keys))
    elif action in ("f", "del"):
        f = one("SELECT * FROM files WHERE code=?", arg)
        if not f or (f["owner"] != uid and uid not in ADMINS):
            await q.edit_message_text("❌ غير موجود.")
        elif action == "del":
            run("DELETE FROM files WHERE code=?", arg)
            await q.edit_message_text("🗑 تم حذف الملف.")
        else:
            link = f"https://t.me/{context.bot.username}?start={arg}"
            await q.edit_message_text(
                f"📄 {html.escape(f['name'])}\n💾 {human(f['size'])}\n⬇️ {f['downloads']}\n👤 <code>{f['owner']}</code>\n🔗 {link}",
                reply_markup=Kb([[Btn("📥 تحميل", callback_data=f"get:{arg}"), Btn("🗑 حذف", callback_data=f"del:{arg}")]]))
    elif action == "get":
        f = one("SELECT * FROM files WHERE code=?", arg)
        if f:
            await send_file(context, uid, f)
    elif action == "adm" and uid in ADMINS:
        await admin_action(q, context, arg)


async def admin_action(q, context, arg):
    context.user_data.pop("state", None)
    if arg == "stats":
        users, banned = one("SELECT COUNT(*), COALESCE(SUM(banned),0) FROM users")
        files, size, downloads = one("SELECT COUNT(*), COALESCE(SUM(size),0), COALESCE(SUM(downloads),0) FROM files")
        text = (f"📊 المستخدمون: {users}\n🚫 المحظورون: {banned}\n📁 الملفات: {files}\n"
                f"💾 الحجم: {human(size)}\n⬇️ التحميلات: {downloads}")
        await q.edit_message_text(text, reply_markup=admin_menu())
    elif arg == "files":
        rows = db.execute("SELECT * FROM files ORDER BY created DESC LIMIT 15").fetchall()
        await q.edit_message_text("🗂 آخر الملفات:", reply_markup=Kb(file_list(rows) + [[Btn("رجوع", callback_data="adm:home")]]))
    elif arg == "maint":
        set_setting("maint", "0" if setting("maint") == "1" else "1")
        await q.edit_message_text("✅ تم التحديث.", reply_markup=admin_menu())
    elif arg == "forward":
        set_setting("forward", "0" if forwarding() else "1")
        await q.edit_message_text("✅ تم التحديث.", reply_markup=admin_menu())
    elif arg in ("force", "referral"):
        on = force_on() if arg == "force" else referral_on()
        set_setting(arg, "0" if on else "1")
        await q.edit_message_text("✅ تم التحديث.", reply_markup=admin_menu())
    elif arg == "home":
        await q.edit_message_text("⚙️ لوحة الأدمن", reply_markup=admin_menu())
    else:
        prompts = {
            "welcome": "أرسل رسالة الواجهة الجديدة، أو 0 للرجوع للرسالة الأصلية.",
            "broadcast": "أرسل رسالة الإذاعة (نص أو ملف).",
            "ban": "أرسل ID المستخدم لحظره.",
            "unban": "أرسل ID المستخدم لفك حظره.",
            "channel": "القنوات الحالية: " + (" ".join(channels()) or "لا يوجد")
                       + "\nأرسل @القناة لإضافتها (أو حذفها إن كانت موجودة)، أو 0 لحذف الكل.",
            "reward": f"أرسل عدد النقاط لكل إحالة (الحالي {setting('reward', '1')}).",
            "cost": f"أرسل تكلفة رفع الملف بالنقاط، 0 = مجاني (الحالي {setting('cost', '0')}).",
            "limit": "أرسل الحد الأقصى لملفات كل مستخدم.",
        }
        context.user_data["state"] = arg
        await q.edit_message_text(prompts[arg] + "\n/cancel للإلغاء")


async def do_broadcast(update, context):
    context.user_data.clear()
    msg = update.message
    ids = [r[0] for r in db.execute("SELECT id FROM users WHERE banned=0")]
    await msg.reply_text(f"⏳ جاري الإرسال إلى {len(ids)}...")

    async def job():
        sent = 0
        for uid in ids:
            for _ in range(2):
                try:
                    await msg.copy(uid)
                    sent += 1
                    break
                except RetryAfter as e:
                    wait = e.retry_after
                    await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)() + 1)
                except TelegramError:
                    break
            await asyncio.sleep(0.05)
        await msg.reply_text(f"📢 وصلت الإذاعة إلى {sent} من {len(ids)}.")

    context.application.create_task(job())


async def text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("state")
    if update.effective_user.id not in ADMINS or not state:
        if await allowed(update, context):
            await update.message.reply_text("أرسل ملفاً لرفعه 👇", reply_markup=main_menu(update.effective_user.id))
        return
    if state == "broadcast":
        return await do_broadcast(update, context)
    value = update.message.text.strip()
    if state == "welcome":
        if len(value) > 3500:
            return await update.message.reply_text("الرسالة طويلة، الحد 3500 حرف.")
        # text_html يحافظ على الخط العريض والروابط
        set_setting("welcome", WELCOME if value == "0" else update.message.text_html)
    elif state == "channel":
        current = channels()
        if value == "0":
            current = []
        elif not value.startswith("@") or "," in value:
            return await update.message.reply_text("المعرف يجب أن يبدأ بـ @")
        elif value in current:
            current.remove(value)
        else:
            try:
                me = await context.bot.get_chat_member(value, context.bot.id)
                assert me.status == "administrator"
            except (TelegramError, AssertionError):
                return await update.message.reply_text("أضف البوت مشرفاً في القناة ثم أعد الإرسال.")
            current.append(value)
        set_setting("channel", ",".join(current))
    else:
        if not value.isdecimal():
            return await update.message.reply_text("أرسل رقماً صحيحاً.")
        if state in ("limit", "reward", "cost"):
            set_setting(state, int(value))
        else:
            cur = run("UPDATE users SET banned=? WHERE id=?", int(state == "ban"), int(value))
            if not cur.rowcount:
                return await update.message.reply_text("المستخدم غير مسجل في البوت.")
    context.user_data.clear()
    await update.message.reply_text("✅ تم.", reply_markup=admin_menu())


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id in ADMINS:
        context.user_data.clear()
        await update.message.reply_text("⚙️ لوحة الأدمن", reply_markup=admin_menu())


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("تم الإلغاء.", reply_markup=main_menu(update.effective_user.id))


async def on_error(update, context):
    logging.error("خطأ", exc_info=context.error)


def main():
    app = Application.builder().token(TOKEN).defaults(Defaults(parse_mode=ParseMode.HTML)).build()
    private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("admin", admin, filters=private))
    app.add_handler(CommandHandler("cancel", cancel, filters=private))
    media = (filters.Document.ALL | filters.PHOTO | filters.VIDEO | filters.AUDIO
             | filters.VOICE | filters.ANIMATION)
    app.add_handler(MessageHandler(private & media, upload))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, text))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_error_handler(on_error)
    app.run_polling()


if __name__ == "__main__":
    main()
