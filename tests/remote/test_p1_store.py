import json
import unittest

from mock_ipc import BASE, Ledger, message
from remote.identity import Unverified
from remote.store import exclusive


class Persistence(Ledger, unittest.TestCase):
    def test_schema_permissions_and_lock_exclusion(self):
        ddl = (BASE/"docs/wxremote-p0-contracts.md").read_text().split("```sql\n")[1].split("```")[0]
        self.assertEqual(ddl, (BASE/"remote/schema.sql").read_text())
        self.assertEqual(len(self.db.execute("SELECT * FROM sqlite_master WHERE type='table'").fetchall()), 8)
        for name, expected in (("journal_mode","wal"),("foreign_keys",1),("synchronous",2),("user_version",1)):
            self.assertEqual(self.db.execute("PRAGMA "+name).fetchone()[0], expected)
        with exclusive(self.m.runtime):
            with self.assertRaises(BlockingIOError), exclusive(self.m.runtime):
                self.fail("second consumer")
        for path in self.m.runtime.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_same_content_different_ids_big_int_and_atomic_rollback(self):
        a = message(9223372036854775807, local_id=55)
        b = message(9223372036854775806, local_id=55)
        with self.assertRaises(ValueError):
            self.ingest(a, message(8,local_id=77, is_self=1))
        self.assertEqual(self.count("tasks"), 0)
        self.assertEqual(self.store.source()["scan_hi_s"], self.now//1000-10)
        self.ingest(a, b, a, b)
        for table in ("tasks","turns","outbox"):
            self.assertEqual(self.count(table), 2)
        row = self.db.execute("SELECT * FROM inbox WHERE svr_id=?", (a["svr_id"],)).fetchone()
        self.assertEqual(row["sort_seq"], str(a["sort_seq"]))
        self.assertEqual(self.store.get(row["body_ref"]), a["text"].encode())
        self.assertEqual(self.first("turns")["state"], "ACK_PENDING")

    def test_isolation_weak_keys_promotion_and_conflict(self):
        self.ingest(message(0, local_id=1), message(0, local_id=2, shard="message_1"),
                    message(0, local_id=2, shard="message_2"))
        self.assertEqual(self.count("outbox"), 0)
        self.ingest(message(99, local_id=2, shard="message_1"))
        self.ingest(message(100, local_id=2, shard="message_1"))
        self.ingest(message(99, "conflict", local_id=2, shard="message_1"))
        self.assertEqual(self.count("tasks"), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox WHERE disposition='QUARANTINE'").fetchone()[0],2)
        self.ingest(message(102, local_id=2, shard="message_2"))
        self.assertEqual(self.count("tasks"), 2)

    def test_two_existing_rows_merge_and_stale_epoch(self):
        self.ingest(message(12,local_id=31), message(0,local_id=31,shard="message_2"))
        self.ingest(message(12,local_id=31,shard="message_2"))
        self.assertEqual(self.count("tasks"), 1)
        self.assertTrue(self.db.execute("SELECT 1 FROM inbox WHERE merged_into IS NOT NULL").fetchone())
        self.store.set_auth("WAIT_LOGIN")
        with self.assertRaises(Unverified):
            self.ingest(message(13))

    def test_v1_id_backfill_and_two_identical_inputs(self):
        when = self.now//1000
        self.ingest(message(0, local_id=6, when=when))
        self.ingest(message(0, local_id=6, when=when))
        self.assertEqual(self.count("tasks"),0)
        self.ingest(message(55, local_id=6, when=when), message(56, local_id=6, when=when))
        self.assertEqual(self.count("inbox"),3)  # baseline plus two distinct IDs
        self.assertEqual(self.count("tasks"),2)
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox WHERE shard IS NOT NULL").fetchone())

    def test_history_wrong_sender_and_untrusted_types(self):
        self.ingest(message(1,when=self.now//1000-15), message(2,when=self.now//1000+60),
                    message(3,sender_id="self"),message(4,is_self=False), message(5,sender_id="filehelper"),
                    message(6,type=49,sub_type=57,quote={}),message(7,attachments=[]),
                    message(8,raw_content="different"),message(10, type=43),message(11, type=10000),
                    message(12, type=3, quote={}))
        self.assertEqual(self.count("tasks"),0)
        self.assertEqual(self.count("outbox"),0)
        self.db.execute("UPDATE sources SET voice_fence=1")
        self.ingest(message(25, type=34))
        self.assertEqual(self.count("tasks"),0)
        self.db.execute("UPDATE sources SET voice_fence=0")
        self.ingest(message(26, type=34))
        self.assertEqual(self.count("tasks"),1)
        # Live WeChat 4.2.1 phone-sent self-chat messages sync with status=3, is_self=False.
        self.ingest(message(27, is_self=False, status=3, text="手机发指令"))
        self.assertEqual(self.count("tasks"),2)
        self.ingest(message(28, is_self=False, status=3, sender_id="other", text="冒充"))
        self.assertEqual(self.count("tasks"),2)
        self.ingest(message(29, type=3, is_self=False, status=3, text="[图片]", raw_content="<msg/>"))
        self.assertEqual(self.count("tasks"),3)

    def test_pause_cancel_away_and_reserved_syntax(self):
        self.ingest(message(1, "/pause"), message(2), message(3,"/away"), message(4,"/resume"))
        self.assertEqual(self.count("tasks"), 0)
        self.assertIsNone(self.store.source()["away_until_ms"])
        self.ingest(message(5, "/away 15m"))
        self.assertEqual(self.store.source()["away_until_ms"], self.now+900000)
        self.ingest(message(6, "/away off"), message(7,"/unknown"),message(8,"#Tbad no"),message(10))
        self.ingest(message(11,"/cancel"))
        self.assertEqual(self.count("tasks"),1)
        self.assertEqual(self.first("tasks")["state"], "CANCELLED")
        self.assertIsNone(self.store.source()["away_until_ms"])

    def test_followup_exactly_once_and_expiry(self):
        self.ingest(message(1))
        task = self.first("tasks")["task_id"]
        self.db.execute("UPDATE tasks SET state='SUCCEEDED',conversation_id='one'")
        self.store.focus(task, self.now)
        self.ingest(message(2),offset=59999)
        self.assertEqual(self.count("tasks"), 1)
        self.assertEqual(self.count("turns"), 2)
        self.ingest(message(3),offset=60000)
        self.assertEqual(self.count("tasks"), 2)
        self.db.execute("UPDATE tasks SET state='SUCCEEDED'")
        self.store.focus(task,self.now)
        self.ingest(message(4),offset=60000)
        self.assertEqual(self.count("tasks"),3)
        self.ingest(message(5,"#"+task+" 请继续"),offset=60000)
        self.assertEqual(self.count("tasks"),3)
        self.assertEqual(self.count("turns"),5)

    def test_approval_requires_exact_open_decision(self):
        self.ingest(message(1))
        t = self.first("turns")
        self.db.execute("UPDATE turns SET conversation_id='c'")
        self.db.execute("UPDATE tasks SET conversation_id='c'")
        self.db.execute("""INSERT INTO decisions(decision_id,request_id,task_id,turn_id,conversation_id,
          version,question_ref,options_json,multiple,route,state,expires_ms)
          VALUES('A234567','r',?,?,'c',1,'q',?,0,'SOCKET','PENDING',?)""",
          (t["task_id"], t["turn_id"], json.dumps([{"id":"1"},{"id":"2","reject":True}]), self.now+10000))
        self.ingest(message(2,"#A234567 1"))
        self.assertEqual(self.first("decisions")["state"], "PENDING")
        with self.store.transaction():
            self.box.queue("decision/A234567/1","选择",self.now,"DECISION",t["task_id"],
                           t["turn_id"],decision="A234567")
        self.db.execute("UPDATE outbox SET state='ACCEPTED' WHERE kind='DECISION'")
        self.ingest(message(3,"#A234567 1,2"),message(4,"#A234567 1"),message(5,"#A234567 2"))
        self.assertEqual(self.first("decisions")["state"],"ANSWERED")
        self.assertEqual(self.count("turns"),1)

    def test_controlled_objects_and_retention(self):
        orphan = self.store.put(b"not referenced")
        self.ingest(message(1))
        self.store.prune(self.now+86400001)
        self.assertFalse((self.store.objects/orphan).exists())
        self.assertTrue(self.store.get(self.first("outbox")["payload_ref"]))
        with self.assertRaises(ValueError):
            self.store.get("../not_an_object")
        self.db.execute("UPDATE outbox SET state='FAILED'")
        self.store.prune(self.now+86400001)
        with self.assertRaises(FileNotFoundError):
            self.store.get(self.first("outbox")["payload_ref"])
