#!/usr/bin/env python3
"""Telegram bot for Neek Segal Language Academy (neeksegal.com).

Stdlib-only long-polling bot. All institute content lives in content.json
so courses/prices/FAQ can be edited without touching code.

Features:
- Course catalog by age group and delivery mode (حضوری/آنلاین/آفلاین)
- Special courses (SpeakJet, Professional Master) and free mini-courses
- Free consultation + placement-test request flow (lead capture)
- Quick English level self-check quiz
- FAQ, about, contact, services, student panel / website links
- Leads stored in SQLite and pushed instantly to admin chat(s)
- Admin: /leads, /stats
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONTENT_PATH = BASE / "content.json"
DB_PATH = Path(os.getenv("DB_PATH", BASE / "data" / "bot.db"))

FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def fa_num(value) -> str:
    return str(value).translate(FA_DIGITS)


def normalize_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", text.translate(EN_DIGITS))
    if digits.startswith("98") and len(digits) == 12:
        digits = "0" + digits[2:]
    if re.fullmatch(r"09\d{9}", digits):
        return digits
    return None


# ---------------------------------------------------------------- API layer
class TelegramAPI:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict | None = None, timeout: int = 65) -> dict:
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error_code": exc.code, "description": str(exc)}
        except Exception as exc:  # network hiccup: caller decides
            return {"ok": False, "description": f"network: {exc}"}

    def send(self, chat_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = keyboard
        return self.call("sendMessage", payload)

    def edit(self, chat_id, message_id, text, keyboard=None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = keyboard
        result = self.call("editMessageText", payload)
        if not result.get("ok"):  # e.g. message too old / unchanged
            return self.send(chat_id, text, keyboard)
        return result

    def answer_callback(self, callback_id, text=""):
        return self.call("answerCallbackQuery",
                         {"callback_query_id": callback_id, "text": text})


def inline(rows):
    """rows: list of rows; each button is (text, callback_data) or (text, url, 'url')."""
    keyboard = []
    for row in rows:
        out = []
        for btn in row:
            if len(btn) == 3 and btn[2] == "url":
                out.append({"text": btn[0], "url": btn[1]})
            else:
                out.append({"text": btn[0], "callback_data": btn[1]})
        keyboard.append(out)
    return {"inline_keyboard": keyboard}


BACK = [("🏠 منوی اصلی", "menu:home")]


# ------------------------------------------------------------------- storage
class Store:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                chat_id INTEGER PRIMARY KEY, first_name TEXT, username TEXT,
                first_seen TEXT DEFAULT (datetime('now','localtime')),
                last_seen TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS sessions(
                chat_id INTEGER PRIMARY KEY, state TEXT);
            CREATE TABLE IF NOT EXISTS leads(
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
                kind TEXT, name TEXT, phone TEXT, age_group TEXT, goal TEXT,
                mode TEXT, preferred_time TEXT, course TEXT, note TEXT,
                status TEXT DEFAULT 'new',
                created_at TEXT DEFAULT (datetime('now','localtime')));
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            """
        )
        self.db.commit()

    def touch_user(self, chat_id, first_name="", username=""):
        self.db.execute(
            "INSERT INTO users(chat_id, first_name, username) VALUES(?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET first_name=excluded.first_name, "
            "username=excluded.username, last_seen=datetime('now','localtime')",
            (chat_id, first_name, username))
        self.db.commit()

    def get_session(self, chat_id) -> dict:
        row = self.db.execute("SELECT state FROM sessions WHERE chat_id=?",
                              (chat_id,)).fetchone()
        return json.loads(row["state"]) if row else {}

    def set_session(self, chat_id, state: dict):
        if state:
            self.db.execute(
                "INSERT INTO sessions(chat_id, state) VALUES(?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET state=excluded.state",
                (chat_id, json.dumps(state, ensure_ascii=False)))
        else:
            self.db.execute("DELETE FROM sessions WHERE chat_id=?", (chat_id,))
        self.db.commit()

    def add_lead(self, chat_id, data: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO leads(chat_id, kind, name, phone, age_group, goal, mode,"
            " preferred_time, course, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (chat_id, data.get("kind", "consult"), data.get("name"), data.get("phone"),
             data.get("age_group"), data.get("goal"), data.get("mode"),
             data.get("preferred_time"), data.get("course"), data.get("note")))
        self.db.commit()
        return cur.lastrowid

    def recent_leads(self, limit=15):
        return self.db.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def stats(self):
        users = self.db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        leads = self.db.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"]
        today = self.db.execute(
            "SELECT COUNT(*) c FROM leads WHERE date(created_at)=date('now','localtime')"
        ).fetchone()["c"]
        return users, leads, today

    def get_meta(self, key, default=""):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key, value):
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        self.db.commit()


# ---------------------------------------------------------------------- quiz
QUIZ = [
    ("She ___ to school every day.", ["go", "goes", "going", "gone"], 1),
    ("I have lived here ___ 2020.", ["for", "from", "since", "at"], 2),
    ("Which word means the opposite of 'ancient'?", ["old", "modern", "rare", "huge"], 1),
    ("If it rains tomorrow, we ___ at home.", ["stay", "stayed", "will stay", "would stayed"], 2),
    ("The report ___ by the manager yesterday.", ["wrote", "was written", "has write", "writing"], 1),
    ("He denied ___ the money.", ["to take", "take", "taking", "taken"], 2),
    ("Scarcely ___ the door when the phone rang.", ["I had closed", "had I closed", "I close", "did I closed"], 1),
    ("Which is closest to 'reluctant'?", ["eager", "unwilling", "certain", "polite"], 1),
]
QUIZ_LEVELS = [
    (2, "A1 (مقدماتی)", "شروع از پایه با مسیر مکالمه‌محور بهترین انتخاب است."),
    (4, "A2 (پایه)", "پایهٔ خوبی دارید؛ با تمرکز روی مکالمه سریع پیشرفت می‌کنید."),
    (6, "B1–B2 (متوسط تا پیش‌متوسط)", "برای روان‌شدن مکالمه، دورهٔ فشردهٔ SpeakJet را پیشنهاد می‌کنیم."),
    (8, "C1 (پیشرفته)", "سطحتان بالاست؛ تعیین سطح دقیق، مسیر تخصصی‌تان را مشخص می‌کند."),
]

GOALS = ["🗣 مکالمهٔ روان", "✈️ مهاجرت / آزمون زبان", "💼 کار و تجارت",
         "🎒 فرزندم", "🎓 تحصیل", "🌍 سفر"]
TIMES = ["🌅 صبح", "☀️ ظهر", "🌇 عصر", "🌙 شب", "📞 هر وقت تماس بگیرید"]


class Bot:
    def __init__(self, api, content: dict, store: Store, admin_ids=()):
        self.api = api
        self.c = content
        self.store = store
        self.admin_ids = set(admin_ids)

    # ------------------------------------------------------------- helpers
    @property
    def inst(self):
        return self.c["institute"]

    def home_text(self):
        i = self.inst
        return (f"سلام! 👋 به ربات <b>{i['name']}</b> خوش آمدید.\n\n"
                f"🎯 {i['tagline']}\n\n"
                "اینجا می‌توانید دوره‌ها را ببینید، <b>مشاورهٔ رایگان</b> بگیرید، "
                "برای <b>تعیین سطح</b> درخواست بدهید و مینی‌دوره‌های رایگان را شروع کنید.\n\n"
                "از کجا شروع کنیم؟ 👇")

    def home_keyboard(self):
        return inline([
            [("🎓 دوره‌ها", "menu:courses"), ("🆓 مشاورهٔ رایگان", "flow:consult")],
            [("📝 تعیین سطح", "menu:placement"), ("🎁 مینی‌دورهٔ رایگان", "menu:free")],
            [("🗣 SpeakJet", "course:speakjet"), ("👩‍🏫 دورهٔ مدرسان PM", "course:pm")],
            [("💰 شهریه و ثبت‌نام", "menu:tuition"), ("🧩 خدمات آموزشگاه", "menu:services")],
            [("ℹ️ دربارهٔ نیک‌سگال", "menu:about"), ("📍 آدرس و تماس", "menu:contact")],
            [("❓ سؤال‌های پرتکرار", "menu:faq"),
             ("🌐 وب‌سایت", self.inst["website"], "url")],
        ])

    def show_home(self, chat_id, message_id=None):
        # Inline buttons under the text only; no duplicate bottom keyboard.
        # Users who still have the old persistent keyboard get it removed once.
        if message_id:
            self.api.edit(chat_id, message_id, self.home_text(), self.home_keyboard())
        elif not self.store.get_meta(f"kb_removed:{chat_id}"):
            self.store.set_meta(f"kb_removed:{chat_id}", "1")
            self.api.send(chat_id, self.home_text(), {"remove_keyboard": True})
            self.api.send(chat_id, "از کجا شروع کنیم؟ 👇", self.home_keyboard())
        else:
            self.api.send(chat_id, self.home_text(), self.home_keyboard())

    def courses_by_age(self, age_id):
        return [c for c in self.c.get("courses", []) if c.get("age_group") == age_id]

    def courses_by_mode(self, mode_id):
        return [c for c in self.c.get("courses", []) if mode_id in c.get("modes", [])]

    def find_course(self, course_id):
        for group in ("courses", "special_courses", "free_courses"):
            for course in self.c.get(group, []):
                if course["id"] == course_id:
                    return course
        return None

    def course_text(self, course):
        lines = [f"<b>{course['title']}</b>", ""]
        if course.get("desc"):
            lines.append(course["desc"])
        meta = []
        if course.get("age"):
            meta.append(f"👥 گروه سنی: {course['age']}")
        if course.get("level"):
            meta.append(f"📊 سطح: {course['level']}")
        if course.get("sessions"):
            meta.append(f"🗓 جلسات: {course['sessions']}")
        if course.get("mode_text"):
            meta.append(f"🧭 روش آموزش: {course['mode_text']}")
        if course.get("price"):
            meta.append(f"💰 شهریه: <b>{course['price']}</b>")
        if meta:
            lines += ["", *meta]
        return "\n".join(lines)

    def course_keyboard(self, course):
        rows = [[("🆓 مشاورهٔ رایگان این دوره", f"flow:course:{course['id']}")]]
        if course.get("url"):
            rows.append([("🌐 مشاهده در سایت", course["url"], "url")])
        rows.append([("🎓 همهٔ دوره‌ها", "menu:courses"), BACK[0]])
        return inline(rows)

    # --------------------------------------------------------------- menus
    def menu_courses(self, chat_id, message_id=None):
        rows = [[(g["title"], f"age:{g['id']}")] for g in self.c["age_groups"]]
        rows.append([("🎯 آمادگی آزمون‌های بین‌المللی", "cat:exam")])
        rows.append([("⭐ دوره‌های پرچمدار", "cat:flagship"),
                     ("📚 جزوات رایگان", "menu:booklets")])
        rows.append([("🏫 حضوری", "mode:inperson"), ("💻 آنلاین", "mode:online"),
                     ("🎧 آفلاین", "mode:offline")])
        rows.append([("⭐ دوره‌های ویژه", "menu:special"),
                     ("🎁 مینی‌دورهٔ رایگان", "menu:free")])
        rows.append(BACK)
        text = ("🎓 <b>دوره‌های نیک‌سگال</b>\n\n"
                "دوره‌ها بر اساس سن و روش آموزش دسته‌بندی شده‌اند؛ هر سه روش "
                "(حضوری، آنلاین، آفلاین) یک سرفصل و یک استاندارد دارند.\n\n"
                "برای چه گروه سنی دوره می‌خواهید؟")
        self._show(chat_id, message_id, text, inline(rows))

    def menu_age(self, chat_id, age_id, message_id=None):
        group = next((g for g in self.c["age_groups"] if g["id"] == age_id), None)
        if not group:
            return self.menu_courses(chat_id, message_id)
        courses = self.courses_by_age(age_id)
        rows = [[(c["title"], f"course:{c['id']}")] for c in courses]
        rows.append([("🆓 مشاورهٔ رایگان برای این گروه سنی", "flow:consult")])
        rows.append([("🎓 بازگشت به دوره‌ها", "menu:courses"), BACK[0]])
        text = f"<b>{group['title']}</b>\n\n{group['desc']}"
        if not courses:
            text += ("\n\nبرای انتخاب دقیق کلاس این گروه سنی، مشاورهٔ رایگان بگیرید؛ "
                     "کارشناسان بر اساس سطح و هدف، بهترین کلاس را پیشنهاد می‌دهند.")
        self._show(chat_id, message_id, text, inline(rows))

    def menu_mode(self, chat_id, mode_id, message_id=None):
        mode = next((m for m in self.c["modes"] if m["id"] == mode_id), None)
        if not mode:
            return self.menu_courses(chat_id, message_id)
        courses = self.courses_by_mode(mode_id)
        rows = [[(c["title"], f"course:{c['id']}")] for c in courses[:20]]
        rows.append([("🆓 مشاورهٔ رایگان", "flow:consult")])
        rows.append([("🎓 بازگشت به دوره‌ها", "menu:courses"), BACK[0]])
        text = (f"<b>{mode['title']}</b> — {fa_num(mode['count'])} دوره\n\n{mode['desc']}")
        self._show(chat_id, message_id, text, inline(rows))

    def menu_category(self, chat_id, cat_id, message_id=None):
        titles = {"exam": ("🎯 آمادگی آزمون‌های بین‌المللی",
                           "آیلتس، تافل، کمبریج و PTE؛ حضوری، آنلاین و آفلاین."),
                  "flagship": ("⭐ دوره‌های پرچمدار نیک‌سگال",
                               "SpeakJet، Professional Master و تربیت مدرس TTC.")}
        title, desc = titles.get(cat_id, titles["exam"])
        rows = []
        if cat_id == "flagship":
            rows += [[(c["title"], f"course:{c['id']}")]
                     for c in self.c["special_courses"]]
        rows += [[(c["title"], f"course:{c['id']}")]
                 for c in self.courses_by_age(cat_id)]
        rows.append([("🆓 مشاورهٔ رایگان", "flow:consult")])
        rows.append([("🎓 بازگشت به دوره‌ها", "menu:courses"), BACK[0]])
        self._show(chat_id, message_id, f"<b>{title}</b>\n\n{desc}", inline(rows))

    def menu_booklets(self, chat_id, message_id=None):
        text = ("📚 <b>جزوات رایگان نیک‌سگال</b>\n\n"
                "جزوه‌های PDF مکالمه و تمرین First Friends و Family and Friends "
                "همراه فایل صوتی، رایگان در سایت:\n"
                "• First Friends 1 (پارت A و B)\n"
                "• Family and Friends 1 تا 4\n"
                "• Starter Practical Speaking")
        rows = [[("📥 دریافت جزوات از سایت", self.inst["booklets"], "url")],
                [("🎁 مینی‌دوره‌های رایگان", "menu:free"), BACK[0]]]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_special(self, chat_id, message_id=None):
        rows = [[(c["title"], f"course:{c['id']}")] for c in self.c["special_courses"]]
        rows.append([("🎓 همهٔ دوره‌ها", "menu:courses"), BACK[0]])
        text = ("⭐ <b>دوره‌های ویژهٔ نیک‌سگال</b>\n\n"
                "دو دوره که نیک‌سگال را می‌شناسانند: SpeakJet برای مکالمهٔ روان و "
                "Professional Master برای حرفه‌ای‌شدن مدرسان.")
        self._show(chat_id, message_id, text, inline(rows))

    def menu_free(self, chat_id, message_id=None):
        rows = [[(f"🎁 {c['title']}", f"course:{c['id']}")] for c in self.c["free_courses"]]
        rows.append([("🆓 مشاورهٔ رایگان", "flow:consult"), BACK[0]])
        text = ("🎁 <b>مینی‌دوره‌های رایگان</b>\n\n"
                "چند درس کوتاه، بدون هزینه و بدون تعهد؛ بهترین راه برای اینکه ببینید "
                "روش تدریس نیک‌سگال به شما می‌آید یا نه.")
        self._show(chat_id, message_id, text, inline(rows))

    def menu_placement(self, chat_id, message_id=None):
        text = ("📝 <b>تعیین سطح نیک‌سگال</b>\n\n"
                "با آزمون آنلاین یا تعیین سطح شفاهی، سطح واقعی‌تان همان روز مشخص می‌شود "
                "تا دقیقاً در کلاس هم‌سطح خودتان شروع کنید.\n\n"
                "دو راه دارید:\n"
                "۱) همین حالا یک <b>تست سریع ۸ سؤالی</b> در ربات بدهید (تقریبی)\n"
                "۲) برای <b>تعیین سطح رسمی و رایگان</b> درخواست ثبت کنید تا کارشناسان هماهنگ کنند")
        rows = [[("🧪 تست سریع سطح من", "quiz:start")],
                [("📝 درخواست تعیین سطح رسمی (رایگان)", "flow:placement")],
                BACK]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_tuition(self, chat_id, message_id=None):
        specials = "\n".join(
            f"• {c['title']}: <b>{c.get('price','')}</b>" for c in self.c["special_courses"])
        text = ("💰 <b>شهریه و ثبت‌نام</b>\n\n"
                f"{specials}\n"
                "• مینی‌دوره‌ها: <b>رایگان</b>\n\n"
                "شهریهٔ کلاس‌های گروهی، خصوصی و آنلاین بر اساس سطح و روش آموزش "
                "متفاوت است؛ دقیق‌ترین عدد را در مشاورهٔ رایگان، متناسب با خودتان می‌گیرید.\n\n"
                "📌 مسیر ثبت‌نام، سه قدم ساده:\n"
                "۱) مشاورهٔ رایگان\n۲) تعیین سطح\n"
                "۳) شروع کلاس متناسب با سطح، هدف و روش دلخواهتان")
        rows = [[("🆓 مشاورهٔ رایگان و اعلام شهریه", "flow:consult")],
                [("🎓 مشاهدهٔ دوره‌ها", "menu:courses"), BACK[0]]]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_services(self, chat_id, message_id=None):
        blocks = [f"<b>{s['title']}</b>\n{s['desc']}" for s in self.c["services"]]
        text = "🧩 <b>خدمات و امکانات نیک‌سگال</b>\n\n" + "\n\n".join(blocks)
        rows = [[("🆓 مشاورهٔ رایگان", "flow:consult"),
                 ("📝 تعیین سطح", "menu:placement")],
                [("🛒 فروشگاه دوره‌ها", self.inst["shop"], "url"),
                 ("📱 پنل زبان‌آموز", self.inst["panel"], "url")],
                [("📝 ثبت‌نام آنلاین آموزشگاه", self.inst["register"], "url"),
                 ("📰 مجلهٔ نیک‌سگال", self.inst["blog"], "url")],
                BACK]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_about(self, chat_id, message_id=None):
        i = self.inst
        text = (f"ℹ️ <b>{i['name']}</b>\n\n{i['about']}\n\n{i['manager_quote']}\n\n"
                "✨ چهار چیزی که نیک‌سگال را متفاوت می‌کند:\n"
                "۱) تمرکز روی مکالمهٔ واقعی، نه حفظ فهرست لغت\n"
                "۲) مسیر یادگیری شفاف از روز اول\n"
                "۳) سه روش حضوری/آنلاین/آفلاین با یک کیفیت\n"
                "۴) پنل شخصی زبان‌آموز برای دوره‌ها، جزوات و گواهی‌نامه‌ها")
        rows = [[("🎓 دوره‌ها", "menu:courses"), ("🆓 مشاورهٔ رایگان", "flow:consult")],
                BACK]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_contact(self, chat_id, message_id=None):
        i = self.inst
        phones = "\n".join(f"☎️ {fa_num(p)}" for p in i["phones"])
        text = (f"📍 <b>آدرس و تماس {i['name']}</b>\n\n"
                f"🏫 {i['address']}\n{phones}\n📱 {fa_num(i['mobile'])}\n"
                f"🕘 {i['hours']}\n✉️ {i['email']}\n🌐 {i['website']}")
        rows = [[("📸 اینستاگرام", i["instagram"], "url"),
                 ("✈️ کانال تلگرام", i["telegram_channel"], "url")],
                [("💬 بله", i["bale"], "url"), ("🎥 روبیکا", i["rubika"], "url")],
                [("🌐 وب‌سایت", i["website"], "url"),
                 ("🆓 درخواست تماس مشاوره", "flow:consult")],
                BACK]
        self._show(chat_id, message_id, text, inline(rows))

    def menu_faq(self, chat_id, message_id=None):
        rows = [[(f"❓ {item['q']}", f"faq:{idx}")]
                for idx, item in enumerate(self.c["faq"])]
        rows.append([("🆓 سؤالم این‌ها نیست؛ مشاوره می‌خواهم", "flow:consult")])
        rows.append(BACK)
        self._show(chat_id, message_id, "❓ <b>سؤال‌های پرتکرار</b>\n\nروی سؤالتان بزنید:",
                   inline(rows))

    def _show(self, chat_id, message_id, text, keyboard):
        if message_id:
            self.api.edit(chat_id, message_id, text, keyboard)
        else:
            self.api.send(chat_id, text, keyboard)

    # ------------------------------------------------------- lead flow
    def start_flow(self, chat_id, kind="consult", course_id=None, message_id=None):
        course = self.find_course(course_id) if course_id else None
        state = {"flow": kind, "step": "name",
                 "course": course["title"] if course else ""}
        self.store.set_session(chat_id, state)
        title = {"consult": "🆓 مشاورهٔ رایگان",
                 "placement": "📝 درخواست تعیین سطح رایگان"}.get(kind, "🆓 مشاورهٔ رایگان")
        extra = f"\nدورهٔ انتخابی: <b>{course['title']}</b>\n" if course else ""
        text = (f"{title}\n{extra}\n"
                "در کمتر از یک دقیقه درخواستتان ثبت می‌شود و کارشناسان نیک‌سگال "
                "با شما تماس می‌گیرند.\n\n👤 نام و نام خانوادگی‌تان را بنویسید:")
        self._show(chat_id, message_id, text,
                   inline([[("❌ انصراف", "flow:cancel")]]))

    def flow_text_input(self, chat_id, text, contact_phone=None):
        state = self.store.get_session(chat_id)
        if not state.get("flow"):
            return False
        step = state.get("step")
        if step == "name":
            name = text.strip()
            if len(name) < 3:
                self.api.send(chat_id, "لطفاً نام کاملتان را بنویسید 🙂")
                return True
            state.update(name=name, step="phone")
            self.store.set_session(chat_id, state)
            keyboard = {"keyboard": [[{"text": "📱 ارسال شمارهٔ من",
                                        "request_contact": True}]],
                        "resize_keyboard": True, "one_time_keyboard": True}
            self.api.send(chat_id,
                          f"ممنون {name} عزیز 🌷\n📱 شمارهٔ موبایلتان را با دکمهٔ زیر "
                          "بفرستید یا همین‌جا تایپ کنید (مثل 09123456789):", keyboard)
            return True
        if step == "phone":
            phone = normalize_phone(contact_phone or text)
            if not phone:
                self.api.send(chat_id, "شماره معتبر نیست؛ یک شمارهٔ موبایل ایرانی "
                                       "۱۱ رقمی بفرستید، مثل 09123456789")
                return True
            state.update(phone=phone, step="age")
            self.store.set_session(chat_id, state)
            rows = [[(g["title"], f"flowset:age_group:{g['title']}")]
                    for g in self.c["age_groups"]]
            rows.append([("❌ انصراف", "flow:cancel")])
            # Remove the share-contact keyboard so nothing duplicates below.
            self.api.send(chat_id, "✅ شماره‌تان ثبت شد.", {"remove_keyboard": True})
            self.api.send(chat_id, "دوره برای چه گروه سنی است؟", inline(rows))
            return True
        self.api.send(chat_id, "لطفاً از دکمه‌های بالا انتخاب کنید 👆")
        return True

    def flow_set(self, chat_id, field, value, message_id=None):
        state = self.store.get_session(chat_id)
        if not state.get("flow"):
            return self.show_home(chat_id, message_id)
        state[field] = value
        nxt = {"age_group": ("goal", "هدف اصلی‌تان از یادگیری زبان چیست؟",
                             [[(g, f"flowset:goal:{g}")] for g in GOALS]),
               "goal": ("mode", "روش آموزش دلخواهتان کدام است؟",
                        [[(m["title"], f"flowset:mode:{m['title']}")]
                         for m in self.c["modes"]]
                        + [[("🤔 نمی‌دانم؛ راهنمایی می‌خواهم", "flowset:mode:راهنمایی می‌خواهم")]]),
               "mode": ("preferred_time", "چه زمانی برای تماس کارشناس مناسب‌تر است؟",
                        [[(t, f"flowset:preferred_time:{t}")] for t in TIMES])}
        if field in nxt:
            step, question, rows = nxt[field]
            state["step"] = step
            self.store.set_session(chat_id, state)
            rows.append([("❌ انصراف", "flow:cancel")])
            self._show(chat_id, message_id, question, inline(rows))
        elif field == "preferred_time":
            state["step"] = "confirm"
            self.store.set_session(chat_id, state)
            kind = "تعیین سطح" if state["flow"] == "placement" else "مشاورهٔ رایگان"
            summary = (f"✅ <b>خلاصهٔ درخواست {kind}</b>\n\n"
                       f"👤 نام: {state.get('name','')}\n"
                       f"📱 موبایل: {fa_num(state.get('phone',''))}\n"
                       f"👥 گروه سنی: {state.get('age_group','')}\n"
                       f"🎯 هدف: {state.get('goal','')}\n"
                       f"🧭 روش آموزش: {state.get('mode','')}\n"
                       f"🕘 زمان تماس: {state.get('preferred_time','')}")
            if state.get("course"):
                summary += f"\n🎓 دوره: {state['course']}"
            summary += "\n\nثبتش کنم؟"
            self._show(chat_id, message_id, summary, inline([
                [("✅ بله، ثبت کن", "flow:confirm")],
                [("❌ انصراف", "flow:cancel")]]))

    def flow_confirm(self, chat_id, message_id=None, user=None):
        state = self.store.get_session(chat_id)
        if not state.get("flow"):
            return self.show_home(chat_id, message_id)
        lead_id = self.store.add_lead(chat_id, {
            "kind": state["flow"], "name": state.get("name"),
            "phone": state.get("phone"), "age_group": state.get("age_group"),
            "goal": state.get("goal"), "mode": state.get("mode"),
            "preferred_time": state.get("preferred_time"),
            "course": state.get("course")})
        self.store.set_session(chat_id, {})
        kind = "تعیین سطح" if state["flow"] == "placement" else "مشاورهٔ رایگان"
        phones = " و ".join(fa_num(p) for p in self.inst["phones"])
        text = (f"🎉 درخواست {kind} شما ثبت شد؛ کد پیگیری: <b>{fa_num(lead_id)}</b>\n\n"
                f"{state.get('name','')} عزیز، کارشناسان نیک‌سگال در زمان انتخابی‌تان "
                f"({state.get('preferred_time','')}) با شمارهٔ {fa_num(state.get('phone',''))} "
                "تماس می‌گیرند.\n\n"
                f"اگر عجله دارید، همین حالا زنگ بزنید: ☎️ {phones}")
        self._show(chat_id, message_id, text, inline([
            [("🎁 تا تماس کارشناس، مینی‌دورهٔ رایگان را ببینم", "menu:free")],
            BACK]))
        self.notify_admins(lead_id, state, user)

    def notify_admins(self, lead_id, state, user=None):
        kind = "📝 تعیین سطح" if state["flow"] == "placement" else "🆓 مشاورهٔ رایگان"
        username = f"@{user.get('username')}" if user and user.get("username") else "—"
        text = (f"🔔 <b>درخواست جدید {kind}</b> — کد {fa_num(lead_id)}\n\n"
                f"👤 {state.get('name','')}\n📱 {state.get('phone','')}\n"
                f"👥 {state.get('age_group','')}\n🎯 {state.get('goal','')}\n"
                f"🧭 {state.get('mode','')}\n🕘 تماس: {state.get('preferred_time','')}")
        if state.get("course"):
            text += f"\n🎓 دوره: {state['course']}"
        text += f"\n✈️ تلگرام: {username}"
        for admin_id in self.admin_ids:
            self.api.send(admin_id, text)

    # --------------------------------------------------------------- quiz
    def quiz_start(self, chat_id, message_id=None):
        self.store.set_session(chat_id, {"quiz": {"q": 0, "score": 0}})
        self.quiz_question(chat_id, message_id)

    def quiz_question(self, chat_id, message_id=None):
        state = self.store.get_session(chat_id)
        quiz = state.get("quiz") or {"q": 0, "score": 0}
        idx = quiz["q"]
        if idx >= len(QUIZ):
            return self.quiz_result(chat_id, quiz["score"], message_id)
        question, options, _ = QUIZ[idx]
        rows = [[(opt, f"quiz:a:{idx}:{i}")] for i, opt in enumerate(options)]
        rows.append([("❌ پایان تست", "menu:placement")])
        text = (f"🧪 <b>تست سریع سطح</b> — سؤال {fa_num(idx + 1)} از {fa_num(len(QUIZ))}\n\n"
                f"<b>{question}</b>")
        self._show(chat_id, message_id, text, inline(rows))

    def quiz_answer(self, chat_id, q_idx, choice, message_id=None):
        state = self.store.get_session(chat_id)
        quiz = state.get("quiz")
        if not quiz or quiz["q"] != q_idx:
            return self.menu_placement(chat_id, message_id)
        if choice == QUIZ[q_idx][2]:
            quiz["score"] += 1
        quiz["q"] += 1
        self.store.set_session(chat_id, {"quiz": quiz})
        self.quiz_question(chat_id, message_id)

    def quiz_result(self, chat_id, score, message_id=None):
        self.store.set_session(chat_id, {})
        level, advice = next((lv, ad) for limit, lv, ad in QUIZ_LEVELS if score <= limit)
        text = (f"🎉 تست تمام شد!\n\n"
                f"امتیاز شما: <b>{fa_num(score)} از {fa_num(len(QUIZ))}</b>\n"
                f"سطح تقریبی: <b>{level}</b>\n\n{advice}\n\n"
                "این تست تقریبی است؛ برای تعیین سطح دقیق و رایگان (آنلاین یا شفاهی) "
                "درخواست ثبت کنید تا دقیقاً در کلاس هم‌سطحتان شروع کنید.")
        self._show(chat_id, message_id, text, inline([
            [("📝 تعیین سطح دقیق و رایگان", "flow:placement")],
            [("🎓 مشاهدهٔ دوره‌ها", "menu:courses"), BACK[0]]]))

    # ------------------------------------------------------------- updates
    def process_update(self, update: dict):
        if "callback_query" in update:
            return self.on_callback(update["callback_query"])
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            return
        user = message.get("from") or {}
        self.store.touch_user(chat_id, user.get("first_name", ""),
                              user.get("username", ""))
        contact = message.get("contact") or {}
        text = (message.get("text") or "").strip()
        if contact.get("phone_number"):
            if self.flow_text_input(chat_id, "", contact["phone_number"]):
                return
        if text.startswith("/"):
            return self.on_command(chat_id, text.split()[0].lower(), user)
        state = self.store.get_session(chat_id)
        if state.get("flow"):
            return self.flow_text_input(chat_id, text)
        self.on_text(chat_id, text)

    def on_command(self, chat_id, command, user):
        if command in ("/start", "/menu"):
            self.store.set_session(chat_id, {})
            self.show_home(chat_id)
        elif command == "/courses":
            self.menu_courses(chat_id)
        elif command == "/consult":
            self.start_flow(chat_id, "consult")
        elif command == "/placement":
            self.menu_placement(chat_id)
        elif command == "/help":
            self.api.send(chat_id,
                          "دستورها:\n/start منوی اصلی\n/courses دوره‌ها\n"
                          "/consult مشاورهٔ رایگان\n/placement تعیین سطح",
                          inline([BACK]))
        elif command in ("/leads", "/stats") and chat_id in self.admin_ids:
            self.admin_command(chat_id, command)
        else:
            self.show_home(chat_id)

    def admin_command(self, chat_id, command):
        if command == "/stats":
            users, leads, today = self.store.stats()
            self.api.send(chat_id, f"📊 کاربران: {fa_num(users)}\n"
                                   f"📥 کل درخواست‌ها: {fa_num(leads)}\n"
                                   f"🆕 امروز: {fa_num(today)}")
            return
        leads = self.store.recent_leads()
        if not leads:
            self.api.send(chat_id, "هنوز درخواستی ثبت نشده است.")
            return
        lines = ["📥 <b>آخرین درخواست‌ها</b>\n"]
        for lead in leads:
            kind = "تعیین سطح" if lead["kind"] == "placement" else "مشاوره"
            lines.append(f"#{fa_num(lead['id'])} {kind} — {lead['name']} — "
                         f"{lead['phone']} — {lead['age_group']} — {lead['created_at']}")
        self.api.send(chat_id, "\n".join(lines))

    REPLY_ACTIONS = {
        "🎓 دوره‌ها": "courses", "🆓 مشاورهٔ رایگان": "consult",
        "📝 تعیین سطح": "placement", "🎁 مینی‌دورهٔ رایگان": "free",
        "🗣 SpeakJet": "speakjet", "💰 شهریه و ثبت‌نام": "tuition",
        "ℹ️ دربارهٔ نیک‌سگال": "about", "📍 آدرس و تماس": "contact",
        "❓ سؤال‌های پرتکرار": "faq", "🌐 سایت و پنل زبان‌آموز": "services",
    }
    KEYWORDS = [
        (("قیمت", "شهریه", "هزینه"), "tuition"),
        (("آدرس", "کجا", "تلفن", "تماس"), "contact"),
        (("مشاوره",), "consult"),
        (("تعیین سطح", "سطحم"), "placement"),
        (("رایگان",), "free"),
        (("کودک", "بچه", "خردسال", "نوجوان"), "courses"),
        (("آنلاین", "حضوری", "آفلاین", "دوره", "کلاس", "ثبت نام", "ثبت‌نام"), "courses"),
    ]

    def on_text(self, chat_id, text):
        action = self.REPLY_ACTIONS.get(text)
        if action is None:
            for words, candidate in self.KEYWORDS:
                if any(w in text for w in words):
                    action = candidate
                    break
        dispatch = {
            "courses": lambda: self.menu_courses(chat_id),
            "consult": lambda: self.start_flow(chat_id, "consult"),
            "placement": lambda: self.menu_placement(chat_id),
            "free": lambda: self.menu_free(chat_id),
            "speakjet": lambda: self.show_course(chat_id, "speakjet"),
            "tuition": lambda: self.menu_tuition(chat_id),
            "about": lambda: self.menu_about(chat_id),
            "contact": lambda: self.menu_contact(chat_id),
            "faq": lambda: self.menu_faq(chat_id),
            "services": lambda: self.menu_services(chat_id),
        }
        if action in dispatch:
            dispatch[action]()
        else:
            self.api.send(chat_id,
                          "متوجه نشدم 🙂 از منو انتخاب کنید یا برای راهنمایی دقیق، "
                          "مشاورهٔ رایگان بگیرید:", self.home_keyboard())

    def show_course(self, chat_id, course_id, message_id=None):
        course = self.find_course(course_id)
        if not course:
            return self.menu_courses(chat_id, message_id)
        self._show(chat_id, message_id, self.course_text(course),
                   self.course_keyboard(course))

    def on_callback(self, callback):
        chat_id = callback["message"]["chat"]["id"]
        message_id = callback["message"]["message_id"]
        user = callback.get("from") or {}
        self.store.touch_user(chat_id, user.get("first_name", ""),
                              user.get("username", ""))
        data = callback.get("data") or ""
        self.api.answer_callback(callback["id"])
        parts = data.split(":")
        head = parts[0]
        if head == "menu":
            target = parts[1] if len(parts) > 1 else "home"
            menus = {"home": lambda: self.show_home(chat_id, message_id),
                     "courses": lambda: self.menu_courses(chat_id, message_id),
                     "special": lambda: self.menu_special(chat_id, message_id),
                     "free": lambda: self.menu_free(chat_id, message_id),
                     "placement": lambda: self.menu_placement(chat_id, message_id),
                     "tuition": lambda: self.menu_tuition(chat_id, message_id),
                     "services": lambda: self.menu_services(chat_id, message_id),
                     "about": lambda: self.menu_about(chat_id, message_id),
                     "contact": lambda: self.menu_contact(chat_id, message_id),
                     "faq": lambda: self.menu_faq(chat_id, message_id),
                     "booklets": lambda: self.menu_booklets(chat_id, message_id)}
            menus.get(target, menus["home"])()
        elif head == "cat":
            self.menu_category(chat_id, parts[1], message_id)
        elif head == "age":
            self.menu_age(chat_id, parts[1], message_id)
        elif head == "mode":
            self.menu_mode(chat_id, parts[1], message_id)
        elif head == "course":
            self.show_course(chat_id, parts[1], message_id)
        elif head == "faq":
            item = self.c["faq"][int(parts[1])]
            self._show(chat_id, message_id, f"❓ <b>{item['q']}</b>\n\n{item['a']}",
                       inline([[("❓ سؤال‌های دیگر", "menu:faq"),
                                ("🆓 مشاورهٔ رایگان", "flow:consult")], BACK]))
        elif head == "flow":
            if parts[1] == "cancel":
                self.store.set_session(chat_id, {})
                self.show_home(chat_id, message_id)
            elif parts[1] == "confirm":
                self.flow_confirm(chat_id, message_id, user)
            elif parts[1] == "course":
                self.start_flow(chat_id, "consult", course_id=parts[2],
                                message_id=message_id)
            else:
                self.start_flow(chat_id, parts[1], message_id=message_id)
        elif head == "flowset":
            self.flow_set(chat_id, parts[1], ":".join(parts[2:]), message_id)
        elif head == "quiz":
            if parts[1] == "start":
                self.quiz_start(chat_id, message_id)
            else:
                self.quiz_answer(chat_id, int(parts[2]), int(parts[3]), message_id)


def load_content() -> dict:
    return json.loads(CONTENT_PATH.read_text(encoding="utf-8"))


def main() -> int:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or ":" not in token:
        print("BOT_TOKEN تنظیم نشده است؛ ربات اجرا نشد.", file=sys.stderr)
        return 2
    admin_ids = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(";", ",").split(",")
                 if x.strip().isdigit()}
    api = TelegramAPI(token)
    me = api.call("getMe")
    if not me.get("ok"):
        print(f"توکن ربات پذیرفته نشد: {me.get('description')}", file=sys.stderr)
        return 3
    print(f"ربات @{me['result'].get('username')} آنلاین شد.", flush=True)
    api.call("setMyDescription", {"description":
        "ربات رسمی آکادمی زبان نیک‌سگال: مشاهدهٔ دوره‌ها و شهریه، مشاورهٔ رایگان، "
        "تعیین سطح و ثبت درخواست در کمتر از یک دقیقه."})
    api.call("setMyShortDescription", {"short_description":
        "دوره‌ها، مشاورهٔ رایگان و تعیین سطح نیک‌سگال"})
    api.call("setMyCommands", {"commands": [
        {"command": "start", "description": "منوی اصلی"},
        {"command": "courses", "description": "دوره‌ها"},
        {"command": "consult", "description": "مشاورهٔ رایگان"},
        {"command": "placement", "description": "تعیین سطح"},
        {"command": "help", "description": "راهنما"},
    ]})
    store = Store()
    bot = Bot(api, load_content(), store, admin_ids)
    offset = int(store.get_meta("offset", "0") or 0)
    while True:
        result = api.call("getUpdates", {"offset": offset, "timeout": 50,
                                         "allowed_updates": ["message", "callback_query"]})
        if not result.get("ok"):
            print(f"getUpdates خطا: {result.get('description')}", file=sys.stderr, flush=True)
            time.sleep(5)
            continue
        for update in result.get("result", []):
            offset = update["update_id"] + 1
            store.set_meta("offset", offset)
            try:
                bot.process_update(update)
            except Exception as exc:  # one bad update must not kill the bot
                print(f"خطا در پردازش آپدیت {update.get('update_id')}: {exc}",
                      file=sys.stderr, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
