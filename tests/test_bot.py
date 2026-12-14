import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import Bot, Store, load_content, normalize_phone  # noqa: E402


class FakeAPI:
    def __init__(self):
        self.sent = []   # (chat_id, text, keyboard)
        self.edited = []

    def send(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text, keyboard))
        return {"ok": True}

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.edited.append((chat_id, message_id, text, keyboard))
        return {"ok": True}

    def answer_callback(self, callback_id, text=""):
        return {"ok": True}

    def all_text(self):
        return "\n".join(t for _, t, _ in self.sent) + "\n".join(
            t for _, _, t, _ in self.edited)


def msg(chat_id, text, user=None):
    return {"message": {"chat": {"id": chat_id}, "text": text,
                        "from": user or {"first_name": "تست", "username": "tester"}}}


def cb(chat_id, data):
    return {"callback_query": {"id": "1", "data": data,
                               "from": {"first_name": "تست", "username": "tester"},
                               "message": {"chat": {"id": chat_id}, "message_id": 10}}}


class BotTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "bot.db")
        self.bot = Bot(self.api, load_content(), self.store, admin_ids={999})
        self.chat = 42

    def tearDown(self):
        self.tmp.cleanup()

    def test_phone_normalization(self):
        self.assertEqual(normalize_phone("09123456789"), "09123456789")
        self.assertEqual(normalize_phone("+98 912 345 6789"), "09123456789")
        self.assertEqual(normalize_phone("۰۹۱۲۳۴۵۶۷۸۹"), "09123456789")
        self.assertIsNone(normalize_phone("12345"))

    def test_start_shows_home_and_courses(self):
        self.bot.process_update(msg(self.chat, "/start"))
        self.assertIn("نیک‌سگال", self.api.all_text())
        self.bot.process_update(cb(self.chat, "menu:courses"))
        self.assertIn("دوره‌های نیک‌سگال", self.api.all_text())
        self.bot.process_update(cb(self.chat, "course:speakjet"))
        self.assertIn("SpeakJet", self.api.all_text())
        self.assertIn("۵٬۰۰۰٬۰۰۰", self.api.all_text())

    def test_consultation_flow_saves_lead_and_notifies_admin(self):
        self.bot.process_update(cb(self.chat, "flow:consult"))
        self.bot.process_update(msg(self.chat, "جواد رشیدی"))
        self.bot.process_update(msg(self.chat, "09123456789"))
        self.bot.process_update(cb(self.chat, "flowset:age_group:🎓 بزرگسالان"))
        self.bot.process_update(cb(self.chat, "flowset:goal:🗣 مکالمهٔ روان"))
        self.bot.process_update(cb(self.chat, "flowset:mode:💻 آموزش آنلاین"))
        self.bot.process_update(cb(self.chat, "flowset:preferred_time:🌇 عصر"))
        self.assertIn("خلاصهٔ درخواست", self.api.all_text())
        self.bot.process_update(cb(self.chat, "flow:confirm"))
        leads = self.store.recent_leads()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["phone"], "09123456789")
        self.assertEqual(leads[0]["kind"], "consult")
        admin_msgs = [t for chat_id, t, _ in self.api.sent if chat_id == 999]
        self.assertTrue(any("درخواست جدید" in t for t in admin_msgs))
        self.assertIn("کد پیگیری", self.api.all_text())

    def test_course_consultation_keeps_course(self):
        self.bot.process_update(cb(self.chat, "flow:course:pm"))
        self.assertIn("Professional Master", self.api.all_text())

    def test_quiz_flow(self):
        from bot import QUIZ
        self.bot.process_update(cb(self.chat, "quiz:start"))
        for idx, (_, _, correct) in enumerate(QUIZ):
            self.bot.process_update(cb(self.chat, f"quiz:a:{idx}:{correct}"))
        self.assertIn("C1", self.api.all_text())

    def test_admin_leads_and_keyword_fallback(self):
        self.bot.process_update(msg(self.chat, "شهریه چقدره؟"))
        self.assertIn("شهریه و ثبت‌نام", self.api.all_text())
        self.bot.process_update(msg(999, "/stats"))
        self.assertIn("کاربران", self.api.all_text())
        # non-admin must not see stats
        self.api.sent.clear()
        self.bot.process_update(msg(self.chat, "/stats"))
        self.assertNotIn("کاربران:", self.api.all_text())


if __name__ == "__main__":
    unittest.main()
