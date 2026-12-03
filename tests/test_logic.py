import pathlib
import re
import unittest

from tga import db, logic

NOW = 1_800_000_000
H = 3600


def mk():
    conn = db.connect(":memory:")
    return conn


def chat(conn, cid, kind="user", category="client", muted=0, last=NOW):
    conn.execute("INSERT INTO chats(id,kind,title,category,muted,last_date) VALUES(?,?,?,?,?,?)",
                 (cid, kind, f"chat{cid}", category, muted, last))


def msg(conn, cid, mid, hours_ago, out=0, text="вопрос?", reply_to=None, mentioned=0):
    conn.execute("INSERT INTO messages(chat_id,id,date,sender_id,out,text,reply_to,mentioned) "
                 "VALUES(?,?,?,?,?,?,?,?)",
                 (cid, mid, NOW - int(hours_ago * H), 1 if out else 2, out, text, reply_to, mentioned))


def cands(conn):
    return {(c["chat_id"], c["msg_id"]) for c in logic.waiting_candidates(conn, NOW)}


class Waiting(unittest.TestCase):
    def test_private_unanswered_past_threshold(self):
        c = mk(); chat(c, 1); msg(c, 1, 1, 30, out=1); msg(c, 1, 2, 10); msg(c, 1, 3, 9)
        self.assertEqual(cands(c), {(1, 3)})          # якорь — последнее входящее

    def test_private_fresh_or_answered(self):
        c = mk(); chat(c, 1); msg(c, 1, 1, 1)         # моложе порога 4 ч
        chat(c, 2); msg(c, 2, 1, 10); msg(c, 2, 2, 9, out=1)   # я ответил
        self.assertEqual(cands(c), set())

    def test_skips_personal_noise_muted_old(self):
        c = mk()
        chat(c, 1, category="personal"); msg(c, 1, 1, 10)
        chat(c, 2, category="noise"); msg(c, 2, 1, 10)
        chat(c, 3, muted=1); msg(c, 3, 1, 10)
        chat(c, 4, last=NOW - 30 * 24 * H); msg(c, 4, 1, 30 * 24)   # старше 14 дней
        chat(c, 5, kind="channel"); msg(c, 5, 1, 10)
        self.assertEqual(cands(c), set())

    def test_group_only_mention_or_reply_to_me(self):
        c = mk(); chat(c, -5, kind="group")
        msg(c, -5, 1, 30, out=1)
        msg(c, -5, 2, 20)                              # просто болтовня
        msg(c, -5, 3, 19, reply_to=1)                  # ответ на моё
        msg(c, -5, 4, 18, mentioned=1)                 # упоминание
        self.assertEqual(cands(c), {(-5, 3), (-5, 4)})
        msg(c, -5, 5, 17, out=1)                       # я написал — всё снято
        self.assertEqual(cands(c), set())

    def test_dismissed_block_does_not_return_until_new_message(self):
        c = mk(); chat(c, 1); msg(c, 1, 1, 10, text="спасибо")
        cs = logic.waiting_candidates(c, NOW)
        logic.save_waiting(c, [{"chat_id": 1, "msg_id": 1, "needs_reply": False,
                                "urgency": 1, "summary": ""}], cs, NOW)
        self.assertEqual(cands(c), set())
        msg(c, 1, 2, 5, text="а счёт когда?")
        self.assertEqual(cands(c), {(1, 2)})

    def test_close_answered(self):
        c = mk(); chat(c, 1); msg(c, 1, 1, 10)
        cs = logic.waiting_candidates(c, NOW)
        logic.save_waiting(c, [{"chat_id": 1, "msg_id": 1, "needs_reply": True,
                                "urgency": 3, "summary": "ждёт счёт"}], cs, NOW)
        self.assertEqual(logic.close_answered(c), 0)
        msg(c, 1, 2, 1, out=1)
        self.assertEqual(logic.close_answered(c), 1)


class ModelJson(unittest.TestCase):
    C = [{"chat_id": 1, "msg_id": 10, "kind": "user"}]

    def ok(self, **kw):
        return {"items": [{"chat_id": 1, "msg_id": 10, "needs_reply": True, "urgency": 2,
                           "summary": "s", **kw}]}

    def test_waiting_ok(self):
        self.assertEqual(logic.check_waiting(self.ok(), self.C)[0]["needs_reply"], True)

    def test_waiting_rejects(self):
        bad = [None, [], {"items": "x"}, self.ok(msg_id=11), self.ok(chat_id="1"),
               self.ok(needs_reply="yes"), self.ok(urgency=9), self.ok(summary=None),
               {"items": self.ok()["items"] * 2}]
        for b in bad:
            with self.assertRaises(logic.BadReply):
                logic.check_waiting(b, self.C)

    def test_promises(self):
        allowed = {(1, 10)}
        good = {"items": [{"chat_id": 1, "msg_id": 10, "direction": "theirs", "who": "Клиент",
                           "what": "оплатить счёт", "due": "2026-12-05"}]}
        self.assertEqual(logic.check_promises(good, allowed)[0]["due"], "2026-12-05")
        for patch in ({"direction": "both"}, {"due": "завтра"}, {"due": "2026-13-40"},
                      {"what": " "}, {"msg_id": 99}):
            bad = {"items": [{**good["items"][0], **patch}]}
            with self.assertRaises(logic.BadReply):
                logic.check_promises(bad, allowed)
        good["items"][0]["due"] = None
        self.assertIsNone(logic.check_promises(good, allowed)[0]["due"])

    def test_sources_must_come_from_input(self):
        with self.assertRaises(logic.BadReply):
            logic.check_sources({"sources": [{"chat_id": 7, "msg_id": 7}]}, {(1, 10)})

    def test_memory_paths(self):
        ok = {"items": [{"file": "people/ivan-petrov.md", "text": "любит кратко"},
                        {"file": "style.md", "text": "без смайлов"}]}
        self.assertEqual(len(logic.check_memory(ok)), 2)
        for f in ("../etc/passwd", "people/../../x.md", "/abs.md", "notes.md", "people/a.sh"):
            with self.assertRaises(logic.BadReply):
                logic.check_memory({"items": [{"file": f, "text": "x"}]})

    def test_categories(self):
        self.assertEqual(logic.check_categories(
            {"items": [{"chat_id": 1, "category": "client"}]}, {1}), {1: "client"})
        with self.assertRaises(logic.BadReply):
            logic.check_categories({"items": [{"chat_id": 1, "category": "vip"}]}, {1})


class Search(unittest.TestCase):
    def test_russian_inflections_and_noise(self):
        c = mk(); chat(c, 1); chat(c, 2, category="noise")
        msg(c, 1, 1, 50, text="Оплату проведём в пятницу")
        msg(c, 1, 2, 40, text="Про погоду")
        msg(c, 2, 1, 30, text="оплата оплата оплата")
        hits = logic.search(c, "когда клиент обещал оплатить?")
        self.assertEqual([(h["chat_id"], h["msg_id"]) for h in hits], [(1, 1)])

    def test_edit_updates_index(self):
        c = mk(); chat(c, 1); msg(c, 1, 1, 5, text="старый договор")
        c.execute("UPDATE messages SET text='новый бюджет' WHERE chat_id=1 AND id=1")
        self.assertEqual(logic.search(c, "договор"), [])
        self.assertEqual(len(logic.search(c, "бюджет")), 1)

    def test_empty_query(self):
        self.assertEqual(logic.search(mk(), "и в на"), [])


class Links(unittest.TestCase):
    def test_links(self):
        self.assertEqual(logic.msg_link(-1001234567890, 5, "supergroup"), "https://t.me/c/1234567890/5")
        self.assertEqual(logic.msg_link(-1001234567890, 5, "channel", "news"), "https://t.me/news/5")
        self.assertIsNone(logic.msg_link(42, 5, "user"))


class Drafts(unittest.TestCase):
    def test_nothing_sent_without_button(self):
        c = mk()
        d = logic.new_draft(c, 1, 10, "привет", [], NOW)
        self.assertIsNone(logic.claim_draft(c, NOW))               # не одобрен — не уходит
        self.assertFalse(logic.approve_draft(c, d, logic.sha("другой текст"), NOW))
        self.assertTrue(logic.approve_draft(c, d, logic.sha("привет"), NOW))
        self.assertFalse(logic.approve_draft(c, d, logic.sha("привет"), NOW))   # второй раз нельзя
        self.assertEqual(logic.claim_draft(c, NOW)["id"], d)
        self.assertIsNone(logic.claim_draft(c, NOW))               # ровно один раз

    def test_stale_approval_expires(self):
        c = mk()
        d = logic.new_draft(c, 1, 10, "привет", [], NOW)
        logic.approve_draft(c, d, logic.sha("привет"), NOW)
        self.assertIsNone(logic.claim_draft(c, NOW + logic.APPROVAL_TTL + 1))
        self.assertEqual(c.execute("SELECT status FROM drafts").fetchone()[0], "cancelled")

    def test_kill_switch_and_tamper(self):
        c = mk()
        d = logic.new_draft(c, 1, 10, "привет", [], NOW)
        logic.approve_draft(c, d, logic.sha("привет"), NOW)
        db.put(c, "sending", "off")
        self.assertIsNone(logic.claim_draft(c, NOW))
        db.put(c, "sending", "on")
        c.execute("UPDATE drafts SET text='подменили' WHERE id=?", (d,))
        self.assertIsNone(logic.claim_draft(c, NOW))
        self.assertEqual(c.execute("SELECT status FROM drafts").fetchone()[0], "failed")


class ReadOnly(unittest.TestCase):
    def test_no_account_mutations_in_source(self):
        """От имени владельца разрешено одно действие — send_message в одном месте."""
        src = "".join(p.read_text() for p in pathlib.Path(logic.__file__).parent.glob("*.py"))
        for banned in ("send_read_acknowledge", "ReadHistory", "ReadMentions", "mark_read",
                       "delete_messages", "DeleteMessages", "edit_message", "EditMessage",
                       "delete_dialog", "UpdateStatus", "forward_messages", "send_file",
                       "JoinChannel", "ImportChatInvite", "SetTyping"):
            self.assertNotIn(banned, src)
        self.assertEqual(len(re.findall(r"\.send_message\(", src)), 1)


if __name__ == "__main__":
    unittest.main()
