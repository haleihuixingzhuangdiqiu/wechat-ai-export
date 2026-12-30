import asyncio
import unittest

from mock_ipc import Ledger, Mock, message
from remote.protocol import MARKER, envelope, parse
from remote.store import Store
from remote.wechat_client import IPCError


class ACK(Ledger, unittest.TestCase):
    def assert_held(self, row):
        self.assertEqual(self.store.task(row["task_id"])["state"], "UNCERTAIN")
        turn = self.db.execute("SELECT state FROM turns WHERE turn_id=?", (row["turn_id"],)).fetchone()
        self.assertEqual(turn[0], "UNCERTAIN")
        self.assertFalse(self.store._active())

    def test_expired_ack_releases_followup_and_implicit_cancel(self):
        self.ingest(message(1))
        old = self.first("outbox")
        self.assertIsNotNone(self.box.next(self.now+599999)[0])
        self.assertEqual(self.box.next(self.now+600000),(None,None))
        self.assertEqual(self.first("outbox")["error_code"], "expired")
        self.assert_held(old)
        self.now += 600000
        self.ingest(message(2,when=self.now//1000))
        row,_ = self.box.next(self.now)
        self.box.finish(row,self.box.claim(row,self.now,"e"),self.now)
        self.db.execute("UPDATE turns SET state='SUCCEEDED' WHERE turn_id=?", (row["turn_id"],))
        self.db.execute("UPDATE tasks SET state='SUCCEEDED',conversation_id='new' WHERE task_id=?",
                        (row["task_id"],))
        self.store.focus(row["task_id"],self.now)
        self.ingest(message(3,"继续",when=self.now//1000),offset=59999)
        self.assertEqual(self.count("tasks"),2)
        self.assertEqual(self.store.task(row["task_id"])["state"],"ACK_PENDING")
        self.ingest(message(4,"/cancel",when=self.now//1000),offset=60000)
        self.assertEqual(self.store.task(row["task_id"])["state"],"CANCELLED")
        self.assert_held(old)

    def test_terminal_rejection_and_malformed_retry(self):
        for sid,status in enumerate((400,403,429,503),100):
            self.ingest(message(sid))
            row,_ = self.box.next(self.now)
            n = self.box.claim(row,self.now,"e")
            self.assertEqual(self.box.finish(row,n,self.now,IPCError(status,{"retry_after_seconds":True})),
                             "BLOCKED")
            self.assert_held(row)

    def test_restart_repairs_preexisting_blocked_ack_without_replay(self):
        self.ingest(message(1))
        self.db.execute("UPDATE outbox SET state='BLOCKED',error_code='403'")
        self.store.close()
        self.store = Store(self.m.runtime,self.m.identity,self.m.root)
        self.db = self.store.db
        self.assert_held(self.first("outbox"))
        self.assertEqual(self.store.outbox.next(self.now),(None,None))
        self.assertEqual(self.count("attempts"),0)

    def test_precommit_rejections_require_recovery_or_expire(self):
        for sid,(status,reason) in enumerate(((401,"unauthorized"),(503,"not_logged_in"),
                                               (503,"too_many_connections"),(503,"bridge_not_ready")),100):
            self.ingest(message(sid))
            row,_ = self.box.next(self.now)
            n = self.box.claim(row,self.now,"e")
            self.assertEqual(self.box.finish(row,n,self.now,IPCError(status,{"error":reason})),"PENDING")
            self.assertEqual(self.box.next(self.now),(None,600))
            self.assertIsNone(self.box.claim(row,self.now,"e"))
            if status == 401:
                self.box.resume_acks("e")
                self.assertIsNone(self.box.next(self.now)[0])
            self.box.resume_acks("fresh")
            self.assertEqual(self.box.next(self.now)[0]["out_id"],row["out_id"])
            self.box.finish(row,self.box.claim(row,self.now,"fresh"),self.now,IPCError(status,{"error":reason}))
            self.box.expire_acks(self.now+600000)
            self.assert_held(row)

    def test_continuation_rejection_does_not_occupy_live_slot_or_revive_cancel(self):
        self.ingest(message(1))
        task = self.first("tasks")["task_id"]
        first = self.first("outbox")
        self.box.finish(first,self.box.claim(first,self.now,"e"),self.now)
        self.db.execute("UPDATE tasks SET state='RUNNING',conversation_id='cid'")
        self.db.execute("UPDATE turns SET state='RUNNING'")
        self.ingest(message(2,"#"+task+" 继续"))
        second,_ = self.box.next(self.now+4000)
        self.box.finish(second,self.box.claim(second,self.now+4000,"e"),self.now+4000,IPCError(403,{}))
        self.assertEqual(self.store.task(task)["state"],"RUNNING")
        self.assertEqual([r[0] for r in self.db.execute("SELECT state FROM turns ORDER BY seq")],
                         ["RUNNING","CANCELLED"])
        self.ingest(message(3,"独立任务"))
        third,_ = self.box.next(self.now+4000)
        n = self.box.claim(third,self.now+4000,"e")
        self.ingest(message(4,"/cancel "+third["task_id"]))
        self.box.finish(third,n,self.now+4000,IPCError(400,{}))
        self.assertEqual(self.store.task(third["task_id"])["state"],"CANCELLED")

    def test_100_command_shaped_echoes_and_utf8_segments(self):
        rows = []
        for i in range(100):
            prefix = ("[AG]", "【AG】", "[AI]", "【AI】")[i % 4]
            rows.append(message(i+100, "\ufeff\u200b \t"+prefix+"\n/resume\n#A234567 1"))
        self.ingest(*rows)
        self.assertEqual(self.count("tasks"),0)
        self.assertEqual(self.count("outbox"),0)
        body = "/pause\n"+"汉字🚀"*3000
        parts = list(envelope(body, "T234567"))
        self.assertGreater(len(parts), 2)
        rebuilt = ""
        for i, key, raw in parts:
            text = raw.decode()
            prefix = f"[AG] T234567 ({i}/{len(parts)}) "
            self.assertTrue(text.startswith(prefix))
            self.assertLessEqual(len(raw),4000)
            self.assertEqual(MARKER.search(text)[1], key)
            self.assertEqual(parse(message(11,text)).kind, "echo")
            rebuilt += text[len(prefix):-len(" · "+key)]
        self.assertEqual(rebuilt, body)
        with self.assertRaises(ValueError):
            list(envelope("bad\0text"))

    def test_priority_and_fractional_cooldown(self):
        self.box.policy(1,20)
        with self.store.transaction():
            self.box.queue("media","media",self.now,"MEDIA")
            self.box.queue("result","result",self.now,"RESULT")
            self.box.queue("status","status",self.now)
        self.ingest(message(1))
        row, delay = self.box.next(self.now,1)
        self.assertEqual((row["priority"],delay),(0,0))
        n = self.box.claim(row,self.now,"e")
        self.assertEqual(self.first("turns")["state"],"ACK_PENDING")
        self.box.finish(row,n,self.now,mono=1)
        self.assertEqual(self.first("turns")["state"],"QUEUED")
        row, delay = self.box.next(self.now+750,1.750)
        self.assertEqual(row["priority"],1)
        self.assertAlmostEqual(delay,.250)
        self.assertEqual(self.box.next(self.now+1000,2)[1],0)

    def test_minute_reservation_and_429_deadline(self):
        self.box.policy(1,20)
        for i in range(16):
            with self.store.transaction():
                self.box.queue("r"+str(i),"ok",self.now,"RESULT")
            row, delay = self.box.next(self.now+i*1000,i)
            self.assertEqual(delay,0)
            n = self.box.claim(row,self.now+i*1000,"e")
            self.box.finish(row,n,self.now+i*1000,mono=i)
        with self.store.transaction():
            self.box.queue("other","ok",self.now+16000)
        self.assertEqual(self.box.next(self.now+16000,16)[1],44)
        self.ingest(message(8),offset=16000)
        row, delay = self.box.next(self.now+16000,16)
        self.assertEqual((row["kind"],delay),("ACK",0))
        error = IPCError(429,{"retry_after_seconds":1})
        n = self.box.claim(row,self.now+16000,"e")
        self.assertEqual(self.box.finish(row,n,self.now+16000,error,16),"PENDING")
        self.assertAlmostEqual(self.box.next(self.now+16980,16.98)[1],.020)
        n = self.box.claim(row,self.now+17000,"e")
        self.assertEqual(self.box.finish(row,n,self.now+17000,error,17),"BLOCKED")
        self.assert_held(row)

    def test_early_echo_wins_over_late_error_and_stripped_suspect(self):
        self.ingest(message(1))
        row = self.first("outbox")
        n = self.box.claim(row,self.now,"e")
        text = self.store.get(row["payload_ref"]).decode()
        self.ingest(message(31,text[5:]))
        self.assertEqual(self.db.execute("SELECT disposition FROM inbox WHERE svr_id='31'").fetchone()[0],"SUSPECT")
        self.assertEqual(self.first("turns")["state"],"ACK_PENDING")
        self.ingest(message(32,text))
        self.assertEqual(self.box.finish(row,n,self.now,TimeoutError()), "RECONCILED")
        self.assertEqual(self.first("turns")["state"],"QUEUED")
        self.assertEqual(self.count("tasks"),1)
        self.assertEqual(self.first("outbox")["receipt_svr"],"32")

    def test_crash_unknown_no_blind_retry_and_reconcile_on_replay(self):
        self.ingest(message(1))
        row = self.first("outbox")
        self.box.claim(row,self.now,"e")
        self.store.close()
        self.store = Store(self.m.runtime,self.m.identity,self.m.root)
        self.db = self.store.db
        self.store.set_auth("ONLINE","e")
        self.assertEqual(self.first("outbox")["state"],"UNKNOWN")
        self.assertEqual(self.store.outbox.next(self.now+61000),(None,None))
        self.assertEqual(self.first("turns")["state"],"ACK_PENDING")
        self.ingest(message(31,self.store.get(row["payload_ref"]).decode()))
        self.assertEqual(self.first("outbox")["state"],"RECONCILED")
        self.assertEqual(self.count("attempts"),1)

    def test_unknown_502_never_resends(self):
        self.ingest(message(1))
        row = self.first("outbox")
        n = self.box.claim(row,self.now,"e")
        self.box.finish(row,n,self.now,IPCError(502,{}))
        self.assertEqual(self.box.next(self.now+61000),(None,None))
        self.assertEqual(self.first("turns")["state"],"ACK_PENDING")


class RealEventMockHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.m = Mock()
        self.addAsyncCleanup(self.m.close)
        await self.m.start()
        await self.m.run()
        await asyncio.wait_for(self.m.bridge.ready.wait(),3)
        # Give synthetic inputs their own post-baseline second without a sleep.
        self.m.store.db.execute("UPDATE sources SET baseline_s=baseline_s-1")

    async def test_drop_after_acceptance(self):
        m = self.m
        m.plans["send"].append("drop")
        m.push(message(10))
        await m.until(lambda: m.store.db.execute("SELECT 1 FROM outbox WHERE state='RECONCILED'").fetchone())
        self.assertEqual(m.counts["send"], 1)
        self.assertEqual(m.store.db.execute("SELECT state FROM turns").fetchone()[0], "QUEUED")

    async def test_rejected_ack_resumes_only_after_verified_new_epoch(self):
        m = self.m
        m.plans["send"].append((401,dict(ok=False,error="unauthorized")))
        m.push(message(72))
        await m.until(lambda:m.counts["status"]>=2 and m.bridge.state=="ONLINE")
        self.assertEqual(m.counts["send"],1)
        await m.start()
        await m.until(lambda:m.bridge.metrics["accepted"]==1)
        self.assertEqual(m.counts["send"],2)
        self.assertEqual(m.store.db.execute("SELECT state FROM turns").fetchone()[0],"QUEUED")

    async def test_repeated_busy_stops_until_external_event(self):
        m = self.m
        m.plans["send"].extend([(503,dict(ok=False,error="too_many_connections"))]*2)
        m.push(message(73))
        await m.until(lambda:m.counts["send"]==2 and m.bridge.state=="DEGRADED")
        self.assertIsNone(m.bridge.retry_at)
        self.assertFalse(m.sent)
        m.bridge.on_event("rescan","server","vnode")
        await m.until(lambda:m.bridge.metrics["accepted"]==1)
        self.assertEqual(len(m.sent),1)

    async def test_receive_echo_before_delayed_http(self):
        m = self.m
        m.early = .35
        m.push(message(11))
        await m.until(lambda: m.store.db.execute("SELECT 1 FROM outbox WHERE state='RECONCILED'").fetchone())
        self.assertEqual(m.store.db.execute("SELECT outcome FROM attempts").fetchone()[0],"SENDING")
        await m.until(lambda:m.bridge.metrics["accepted"]==1)
        self.assertEqual(len(m.sent),1)

    async def test_429_retry_once(self):
        m = self.m
        m.plans["send"].append((429,dict(ok=False,error="rate_limited_per_chat",retry_after_seconds=1)))
        m.push(message(13))
        await m.until(lambda:m.bridge.metrics["accepted"]==1)
        a,b = m.store.db.execute("SELECT * FROM attempts ORDER BY attempt").fetchall()
        self.assertGreaterEqual(b["start_ms"],a["retry_ms"])
        self.assertEqual(m.counts["send"],2)
        self.assertEqual(len(m.sent),1)
