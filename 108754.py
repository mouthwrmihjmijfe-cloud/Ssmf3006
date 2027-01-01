# -*- coding: utf-8 -*-
"""
بوت استضافة ملفات بايثون
التثبيت:  pip install pyTelegramBotAPI     (Python 3.10 أو أحدث)
التشغيل:  python bot.py
"""
import ast
import atexit
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import telebot
from telebot.types import InlineKeyboardMarkup as KB, InlineKeyboardButton

# ============ الإعدادات ============
TOKEN = "9267478065:AAEjyKJnd7FALfWqd9V0cQSKlJtxN12FWqI"   # من @BotFather
ADMIN_ID = 7540345885
MAX_FILE_SIZE = 1024 * 1024       # 1MB
# ===================================

PENDING_SQL = "SELECT COUNT(*) FROM files WHERE status='pending'"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
FILES = os.path.join(DATA, "files")
os.makedirs(FILES, exist_ok=True)

class Btn(InlineKeyboardButton):
    """زر ملون: أحمر للخطر، أخضر للتشغيل والقبول، أزرق للباقي"""
    def to_dict(self):
        d = super().to_dict()
        data, text = d.get("callback_data", ""), d.get("text", "")
        if (text.endswith("❌") or data.startswith(("f:del", "f:stop", "a:no:", "a:delch", "a:stopall", "a:ask:ban"))):
            d["style"] = "danger"
        elif (text.endswith("✅") or data == "upload" or data == "check"
              or data.startswith(("f:run", "a:ok:", "a:ask:unban", "a:ask:addch"))):
            d["style"] = "success"
        else:
            d["style"] = "primary"
        return d


bot = telebot.TeleBot(TOKEN, num_threads=8)
LOCK = threading.RLock()
db = sqlite3.connect(os.path.join(DATA, "hostbot.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
PROCS = {}     # file_id -> Popen
BUSY = set()   # ملفات في طور التشغيل/التثبيت
STATE = {}     # user_id -> (action, arg)

DEFAULTS = {"bot_on": 1, "points_on": 1, "ref_on": 1, "force_on": 1, "approval": 1,
            "ref_points": 1, "upload_cost": 2, "welcome_points": 2, "max_files": 3}

# أسماء الاستيراد التي تختلف عن اسم المكتبة في pip
PIP_NAMES = {"telebot": "pyTelegramBotAPI", "telegram": "python-telegram-bot",
             "cv2": "opencv-python-headless", "PIL": "Pillow", "bs4": "beautifulsoup4",
             "yaml": "PyYAML", "dotenv": "python-dotenv", "Crypto": "pycryptodome",
             "sklearn": "scikit-learn", "discord": "discord.py", "dateutil": "python-dateutil"}


def q(sql, args=()):
    with LOCK:
        cur = db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
        return rows


def one(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def init_db():
    q("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, points INTEGER DEFAULT 0,
         referrer INTEGER, joined INTEGER DEFAULT 0, banned INTEGER DEFAULT 0)""")
    q("""CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER,
         name TEXT, status TEXT, paid INTEGER DEFAULT 0)""")
    q("CREATE TABLE IF NOT EXISTS channels(chat TEXT PRIMARY KEY)")
    q("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v INTEGER)")
    for k, v in DEFAULTS.items():
        q("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))


def cfg(k):
    return one("SELECT v FROM settings WHERE k=?", (k,))["v"]


def set_cfg(k, v):
    q("UPDATE settings SET v=? WHERE k=?", (v, k))


def get_user(uid):
    return one("SELECT * FROM users WHERE id=?", (uid,))


def send(uid, text, kb=None):
    try:
        return bot.send_message(uid, text[:4000], reply_markup=kb)
    except Exception as e:
        print("send error:", e)


def keyboard(*rows):
    kb = KB()
    for row in rows:
        kb.row(*[Btn(t, callback_data=d) for t, d in row])
    return kb


# ---------- المسارات والتشغيل ----------
def fdir(fid):
    return os.path.join(FILES, str(fid))


def main_py(fid):
    return os.path.join(fdir(fid), "main.py")


def log_path(fid):
    return os.path.join(fdir(fid), "log.txt")


def is_running(fid):
    p = PROCS.get(fid)
    return p is not None and p.poll() is None


def detect_libs(fid):
    try:
        with open(main_py(fid), encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except Exception:
        return []
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return sorted(PIP_NAMES.get(n, n) for n in names if n not in sys.stdlib_module_names)


def pip_install(fid, libs):
    # منع تمرير خيارات أو روابط إلى pip
    libs = [x for x in libs if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(==[0-9A-Za-z.]+)?", x)]
    if not libs:
        return True, "لا توجد مكتبات للتثبيت"
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--target",
           os.path.join(fdir(fid), "libs")] + libs
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=clean_env(fid))
        return r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    except Exception as e:
        return False, str(e)


def clean_env(fid):
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(HOME=fdir(fid), PYTHONPATH=os.path.join(fdir(fid), "libs"),
               PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    return env


def start_file(fid, notify):
    with LOCK:
        if fid in BUSY or is_running(fid):
            return send(notify, "⏳ الملف يعمل أو في طور التشغيل.")
        BUSY.add(fid)

    def job():
        try:
            send(notify, f"⏳ تثبيت المكتبات للملف #{fid} ...")
            ok, out = pip_install(fid, detect_libs(fid))
            if not ok:
                send(notify, "⚠️ فشل تثبيت بعض المكتبات (ثبتها يدويا):\n" + out)
            row = one("SELECT * FROM files WHERE id=?", (fid,))
            if not row or row["status"] == "pending":
                return
            with open(log_path(fid), "w") as log:
                PROCS[fid] = subprocess.Popen(
                    [sys.executable, "main.py"], cwd=fdir(fid), env=clean_env(fid),
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True)
            q("UPDATE files SET status='running' WHERE id=?", (fid,))
            time.sleep(3)
            if is_running(fid):
                send(notify, f"✅ الملف #{fid} يعمل الآن.")
            else:
                send(notify, f"❌ الملف #{fid} توقف، شوف السجل:\n" + read_log(fid))
        except Exception as e:
            send(notify, f"❌ خطأ: {e}")
        finally:
            BUSY.discard(fid)

    threading.Thread(target=job, daemon=True).start()


def kill(fid):
    p = PROCS.pop(fid, None)
    if p and p.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
            p.wait(timeout=5)
        except Exception as e:
            print("kill error:", e)


def stop_file(fid):
    kill(fid)
    q("UPDATE files SET status='stopped' WHERE id=? AND status='running'", (fid,))


def delete_file(fid):
    kill(fid)
    q("DELETE FROM files WHERE id=?", (fid,))
    shutil.rmtree(fdir(fid), ignore_errors=True)


def read_log(fid):
    try:
        with open(log_path(fid), "rb") as f:
            f.seek(max(0, os.path.getsize(log_path(fid)) - 3000))
            return f.read().decode("utf-8", "replace") or "السجل فارغ"
    except OSError:
        return "لا يوجد سجل"


# ---------- الاشتراك الإجباري والإحالة ----------
def not_joined(uid):
    if uid == ADMIN_ID or not cfg("force_on"):
        return []
    missing = []
    for c in q("SELECT chat FROM channels"):
        try:
            if bot.get_chat_member(c["chat"], uid).status in ("left", "kicked"):
                missing.append(c["chat"])
        except Exception:
            missing.append(c["chat"])
    return missing


def gate(uid):
    """يرجع True إذا المستخدم مسموح له"""
    u = get_user(uid)
    if not u:
        send(uid, "أرسل /start")
        return False
    if uid != ADMIN_ID:
        if u["banned"]:
            send(uid, "🚫 أنت محظور.")
            return False
        if not cfg("bot_on"):
            send(uid, "🛠 البوت متوقف مؤقتا.")
            return False
    missing = not_joined(uid)
    if missing:
        kb = KB()
        for c in missing:
            kb.add(Btn("📢 " + c, url="https://t.me/" + c.lstrip("@")))
        kb.add(Btn("✅ تحققت", callback_data="check"))
        send(uid, "اشترك في القنوات أولا:", kb)
        return False
    if not u["joined"]:
        q("UPDATE users SET joined=1 WHERE id=?", (uid,))
        if u["referrer"] and cfg("points_on") and cfg("ref_on"):
            q("UPDATE users SET points=points+? WHERE id=?", (cfg("ref_points"), u["referrer"]))
            send(u["referrer"], f"🎉 إحالة جديدة: +{cfg('ref_points')} نقطة")
    return True


def menu(uid):
    rows = [[("📤 رفع ملف", "upload"), ("📁 ملفاتي", "myfiles")]]
    if cfg("points_on"):
        rows.append([("💰 نقاطي / الإحالة", "points")])
    rows.append([("✉️ مراسلة الأدمن", "contact")])
    if uid == ADMIN_ID:
        rows.append([("👑 لوحة الأدمن", "a:panel")])
    send(uid, "🤖 استضافة ملفات بايثون\nاختر:", keyboard(*rows))


@bot.message_handler(commands=["start", "cancel"])
def start(m):
    if m.chat.type != "private":
        return
    uid = m.from_user.id
    STATE.pop(uid, None)
    if not get_user(uid):
        parts = m.text.split()
        ref = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        if ref == uid or (ref and not get_user(ref)):
            ref = None
        q("INSERT OR IGNORE INTO users(id,points,referrer) VALUES(?,?,?)",
          (uid, cfg("welcome_points"), ref))
    if gate(uid):
        menu(uid)


# ---------- لوحة الأدمن ----------
def admin_panel(uid):
    on = lambda k: "✅" if cfg(k) else "❌"
    send(uid, "👑 لوحة الأدمن", keyboard(
        [("📊 إحصائيات", "a:stats"), ("📢 إذاعة", "a:ask:broadcast")],
        [(f"البوت {on('bot_on')}", "a:tg:bot_on"), (f"الموافقة {on('approval')}", "a:tg:approval")],
        [(f"النقاط {on('points_on')}", "a:tg:points_on"), (f"الإحالة {on('ref_on')}", "a:tg:ref_on")],
        [(f"اشتراك إجباري {on('force_on')}", "a:tg:force_on")],
        [("➕ قناة", "a:ask:addch"), ("➖ القنوات", "a:channels")],
        [("نقاط الإحالة", "a:ask:ref_points"), ("سعر الرفع", "a:ask:upload_cost")],
        [("نقاط الترحيب", "a:ask:welcome_points"), ("أقصى ملفات", "a:ask:max_files")],
        [("💰 إضافة/خصم نقاط", "a:ask:give")],
        [("🚫 حظر", "a:ask:ban"), ("♻️ فك الحظر", "a:ask:unban")],
        [("⏳ المعلقة", "a:list:pending"), ("📂 كل الملفات", "a:list:all")],
        [("⛔ إيقاف كل الملفات", "a:stopall"), ("💾 نسخة القاعدة", "a:backup")]))


def admin_action(uid, parts):
    act = parts[1]
    if act == "panel":
        admin_panel(uid)
    elif act == "tg" and parts[2] in DEFAULTS:
        set_cfg(parts[2], 0 if cfg(parts[2]) else 1)
        if parts[2] == "approval" and not cfg("approval"):
            send(uid, "⚠️ خطر: أي ملف سيعمل مباشرة ويمكنه سرقة التوكن وملفات الآخرين.")
        admin_panel(uid)
    elif act == "ask":
        hints = {"broadcast": "أرسل الرسالة (نص، صورة، أي شيء)",
                 "addch": "أرسل @يوزر القناة (البوت لازم يكون أدمن فيها)",
                 "give": "أرسل: ID العدد   (مثال: 12345 10 أو 12345 -5)",
                 "ban": "أرسل ID", "unban": "أرسل ID"}
        STATE[uid] = (parts[2], None)
        send(uid, hints.get(parts[2], "أرسل العدد الجديد") + "\n/cancel للإلغاء")
    elif act == "stats":
        n = lambda s: one(s)[0]
        send(uid, f"👥 المستخدمين: {n('SELECT COUNT(*) FROM users')}\n"
                  f"📁 الملفات: {n('SELECT COUNT(*) FROM files')}\n"
                  f"▶️ تعمل: {sum(is_running(i) for i in list(PROCS))}\n"
                  f"⏳ معلقة: {n(PENDING_SQL)}\n"
                  f"💾 المساحة الحرة: {shutil.disk_usage(BASE).free // 1024**2} MB")
    elif act == "channels":
        rows = [[("❌ " + c["chat"], "a:delch:" + c["chat"])] for c in q("SELECT chat FROM channels")]
        send(uid, "اضغط للحذف:" if rows else "لا توجد قنوات", keyboard(*rows))
    elif act == "delch":
        q("DELETE FROM channels WHERE chat=?", (parts[2],))
        send(uid, "تم الحذف ✅")
    elif act == "list":
        sql = "SELECT * FROM files"
        if parts[2] == "pending":
            sql += " WHERE status='pending'"
        list_files(uid, q(sql + " ORDER BY id DESC LIMIT 50"))
    elif act == "stopall":
        for f in q("SELECT id FROM files WHERE status='running'"):
            stop_file(f["id"])
        send(uid, "⛔ تم إيقاف كل الملفات")
    elif act == "backup":
        with open(os.path.join(DATA, "hostbot.db"), "rb") as f:
            bot.send_document(uid, f)
    elif act in ("ok", "no"):
        fid = int(parts[2])
        row = one("SELECT * FROM files WHERE id=? AND status='pending'", (fid,))
        if not row:
            return send(uid, "تمت معالجته من قبل")
        if act == "ok":
            q("UPDATE files SET status='stopped' WHERE id=?", (fid,))
            send(row["uid"], f"✅ تم قبول ملفك #{fid}")
            start_file(fid, row["uid"])
        else:
            q("UPDATE users SET points=points+? WHERE id=?", (row["paid"], row["uid"]))
            delete_file(fid)
            send(row["uid"], f"❌ تم رفض ملفك #{fid} (رجعت نقاطك)")
        send(uid, "تم ✅")


def list_files(uid, rows):
    if not rows:
        return send(uid, "لا توجد ملفات")
    buttons = []
    for f in rows:
        icon = "⏳" if f["status"] == "pending" else ("🟢" if is_running(f["id"]) else "🔴")
        buttons.append([(f"{icon} #{f['id']} {f['name'][:30]}", f"f:open:{f['id']}")])
    send(uid, "الملفات:", keyboard(*buttons))


def file_action(uid, act, fid):
    row = one("SELECT * FROM files WHERE id=?", (fid,))
    if not row or (row["uid"] != uid and uid != ADMIN_ID):
        return send(uid, "الملف غير موجود")
    pending = row["status"] == "pending"
    if act == "open":
        rows = [[("📜 السجل", f"f:log:{fid}"), ("⬇️ تحميل", f"f:get:{fid}")]]
        if not pending:
            rows.append([("▶️ تشغيل", f"f:run:{fid}"), ("⏹ إيقاف", f"f:stop:{fid}")])
            rows.append([("📦 تثبيت مكتبة", f"f:lib:{fid}")])
        elif uid == ADMIN_ID:
            rows.append([("✅ قبول", f"a:ok:{fid}"), ("❌ رفض", f"a:no:{fid}")])
        rows.append([("🗑 حذف", f"f:del:{fid}")])
        send(uid, f"#{fid} {row['name']}\nصاحبه: {row['uid']}\nالحالة: {row['status']}", keyboard(*rows))
    elif act == "log":
        send(uid, read_log(fid))
    elif act == "get":
        with open(main_py(fid), "rb") as f:
            bot.send_document(uid, f, visible_file_name=row["name"])
    elif act == "del":
        if pending:  # رجع النقاط
            q("UPDATE users SET points=points+? WHERE id=?", (row["paid"], row["uid"]))
        delete_file(fid)
        send(uid, "🗑 تم الحذف")
    elif act == "stop":
        stop_file(fid)
        send(uid, "⏹ تم الإيقاف")
    elif act in ("run", "lib") and not pending:
        if act == "run":
            start_file(fid, uid)
        else:
            STATE[uid] = ("lib", fid)
            send(uid, "أرسل اسم المكتبة (أو عدة أسماء بمسافة)\n/cancel للإلغاء")


@bot.callback_query_handler(func=lambda c: True)
def callbacks(c):
    uid, parts = c.from_user.id, c.data.split(":", 2)
    try:
        bot.answer_callback_query(c.id)
        if not gate(uid):
            return
        STATE.pop(uid, None)
        if parts[0] == "a":
            if uid == ADMIN_ID:
                admin_action(uid, parts)
        elif parts[0] == "f":
            file_action(uid, parts[1], int(parts[2]))
        elif c.data == "check":
            menu(uid)
        elif c.data == "upload":
            cost = f"\nالسعر: {cfg('upload_cost')} نقطة" if cfg("points_on") else ""
            send(uid, "أرسل ملف .py" + cost)
        elif c.data == "myfiles":
            list_files(uid, q("SELECT * FROM files WHERE uid=? ORDER BY id DESC", (uid,)))
        elif c.data == "points" and cfg("points_on"):
            text = f"💰 نقاطك: {get_user(uid)['points']}"
            if cfg("ref_on"):
                text += (f"\n🔗 https://t.me/{bot.get_me().username}?start={uid}"
                         f"\nكل إحالة = {cfg('ref_points')} نقطة")
            send(uid, text)
        elif c.data == "contact":
            STATE[uid] = ("contact", None)
            send(uid, "أرسل رسالتك أو ملفك للأدمن\n/cancel للإلغاء")
    except Exception as e:
        print("callback error:", e)
        send(uid, "❌ حدث خطأ، حاول مرة أخرى")


# ---------- استقبال الرسائل والملفات ----------
def upload(m):
    uid, doc = m.from_user.id, m.document
    name = os.path.basename(doc.file_name or "")
    if not name.lower().endswith(".py"):
        return send(uid, "أرسل ملف .py فقط")
    if doc.file_size > MAX_FILE_SIZE:
        return send(uid, "الملف كبير جدا (الحد 1MB)")
    data = bot.download_file(bot.get_file(doc.file_id).file_path)
    with LOCK:  # يمنع خصم خاطئ عند إرسال عدة ملفات معا
        count = one("SELECT COUNT(*) FROM files WHERE uid=?", (uid,))[0]
        if uid != ADMIN_ID and count >= cfg("max_files"):
            return send(uid, "وصلت للحد الأقصى، احذف ملفا")
        cost = cfg("upload_cost") if cfg("points_on") and uid != ADMIN_ID else 0
        if get_user(uid)["points"] < cost:
            return send(uid, f"نقاطك غير كافية (تحتاج {cost})")
        q("UPDATE users SET points=points-? WHERE id=?", (cost, uid))
        status = "pending" if cfg("approval") and uid != ADMIN_ID else "stopped"
        fid = db.execute("INSERT INTO files(uid,name,status,paid) VALUES(?,?,?,?)",
                         (uid, name, status, cost)).lastrowid
        db.commit()
    os.makedirs(fdir(fid), exist_ok=True)
    with open(main_py(fid), "wb") as f:
        f.write(data)
    if status == "pending":
        send(uid, f"⏳ ملفك #{fid} ينتظر موافقة الأدمن")
        libs = ", ".join(detect_libs(fid)) or "لا شيء"
        bot.send_document(ADMIN_ID, doc.file_id,
                          caption=f"ملف #{fid} من {uid}\nالمكتبات: {libs}"[:1000],
                          reply_markup=keyboard([("✅ قبول", f"a:ok:{fid}"), ("❌ رفض", f"a:no:{fid}")]))
    else:
        start_file(fid, uid)


def handle_state(m, action, arg):
    uid, text = m.from_user.id, (m.text or "").strip()
    if action == "contact":
        bot.forward_message(ADMIN_ID, uid, m.message_id)
        send(ADMIN_ID, f"من المستخدم: {uid}")
        return send(uid, "✅ تم الإرسال")
    if action == "lib":
        row = one("SELECT * FROM files WHERE id=?", (arg,))
        if not row or row["status"] == "pending":
            return send(uid, "الملف غير متاح")
        send(uid, "⏳ جاري التثبيت...")
        ok, out = pip_install(arg, text.split())
        return send(uid, ("✅ " if ok else "❌ ") + out + "\nاضغط تشغيل من ملفاتي")
    if uid != ADMIN_ID:
        return
    if action == "broadcast":
        sent = 0
        for u in q("SELECT id FROM users"):
            try:
                bot.copy_message(u["id"], uid, m.message_id)
                sent += 1
            except Exception:
                pass
            time.sleep(0.05)
        send(uid, f"📢 وصلت إلى {sent}")
    elif action == "addch":
        if not text.startswith("@"):
            return send(uid, "لازم يبدأ بـ @")
        try:
            if bot.get_chat_member(text, bot.get_me().id).status != "administrator":
                return send(uid, "ارفع البوت أدمن في القناة أولا")
        except Exception:
            return send(uid, "القناة غير موجودة أو البوت ليس أدمن")
        q("INSERT OR IGNORE INTO channels VALUES(?)", (text,))
        send(uid, "✅ تمت إضافة القناة")
    elif action in ("ban", "unban") and text.isdigit():
        q("UPDATE users SET banned=? WHERE id=?", (int(action == "ban"), int(text)))
        if action == "ban":
            for f in q("SELECT id FROM files WHERE uid=?", (int(text),)):
                stop_file(f["id"])
        send(uid, "✅ تم")
    elif action == "give" and re.fullmatch(r"\d+\s+-?\d+", text):
        target, amount = map(int, text.split())
        if not get_user(target):
            return send(uid, "المستخدم غير موجود")
        q("UPDATE users SET points=MAX(0,points+?) WHERE id=?", (amount, target))
        send(uid, "✅ تم")
        send(target, f"💰 رصيدك الآن: {get_user(target)['points']}")
    elif action in DEFAULTS and re.fullmatch(r"\d{1,6}", text):
        set_cfg(action, int(text))
        send(uid, "✅ تم الحفظ")
    else:
        send(uid, "❌ قيمة غير صحيحة، أعد المحاولة من اللوحة")


@bot.message_handler(content_types=["text", "document", "photo", "video", "voice", "audio"])
def messages(m):
    if m.chat.type != "private":
        return
    uid = m.from_user.id
    try:
        if not gate(uid):
            return
        if uid in STATE:
            handle_state(m, *STATE.pop(uid))
        elif m.content_type == "document":
            upload(m)
        else:
            menu(uid)
    except Exception as e:
        print("message error:", e)
        send(uid, "❌ حدث خطأ، حاول مرة أخرى")


def shutdown():
    for fid in list(PROCS):
        kill(fid)   # تبقى الحالة running لتعود بعد إعادة التشغيل


if __name__ == "__main__":
    init_db()
    atexit.register(shutdown)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    for f in q("SELECT id,uid FROM files WHERE status='running'"):
        start_file(f["id"], f["uid"])
    print("Bot started")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
