import asyncio
import json
import os
import unittest
from pathlib import Path

from mock_ipc import Mock, message
from remote.agy_runner import Runner, parse_output
from remote.daemon import Bridge
from remote.media import Media
from remote.store import Store, millis


class Rig(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertEqual(os.environ.get("WXREMOTE_TEST_ONLY"), "1")
        self.m = m = Mock()
        await m.start(upload=True)
        self.other = m.root/"other"
        self.other.mkdir()
        self.store = m.store = Store(m.runtime, m.identity, m.root)
        self.db, self.box = m.store.db, m.store.outbox
        self.runner = Runner([m.root,self.other], fake=True, timeout=4, grace=.15)
        self.media = Media(m.store, paired=True)
        self.bridge = m.bridge = Bridge(m.store, None, m.factory,
            lambda: json.loads(m.policy_file.read_text()), True, runner=self.runner, media=self.media)
        await self.bridge.probe(0)
        self.epoch = self.bridge.client.service.epoch
        t = millis()-10000
        self.store.ingest([],t//1000,t,self.epoch,baseline=t//1000)
        self.schedule = self.bridge.scheduler
        self.sid = 100

    async def asyncTearDown(self):
        await self.schedule.close()
        if self.bridge.cleanup_timer:
            self.bridge.cleanup_timer.cancel()
        await self.m.close()

    def ingest(self, body, **kw):
        self.sid += 1
        row = message(self.sid, body, **kw)
        self.m.rows.append(row)
        now = millis()
        self.store.ingest([row], now//1000, now, self.epoch)
        return row

    def row(self, table, where="1", *values):
        return self.db.execute("SELECT * FROM "+table+" WHERE "+where+" ORDER BY rowid DESC LIMIT 1",
                               values).fetchone()

    def new(self, body, ack=True, **kw):
        self.ingest(body, **kw)
        row = self.row("outbox")
        self.assertEqual(row["kind"],"ACK")
        if ack:
            self.accept(row)
        return row["task_id"]

    def accept(self, row, error=None):
        n = self.box.claim(row,millis(),self.epoch)
        return self.box.finish(row,n,millis(),error)

    async def execute(self, body, **kw):
        task = self.new(body, **kw)
        turn = self.schedule.claim()
        self.assertEqual(task,turn.task)
        await turn.execute()
        return self.row("turns","turn_id=?",turn.id)

    def calls(self):
        path = self.m.root/"calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async def until(self, predicate, timeout=3):
        async def wait():
            while not predicate():
                self.bridge.changed.clear()
                await self.bridge.changed.wait()
        await asyncio.wait_for(wait(), timeout)


class RunnerCases(Rig):
    async def test_distinct_sessions_explicit_resume_and_environment(self):
        os.environ["WXREMOTE_TEST_SECRET"] = "no"
        self.addCleanup(os.environ.pop,"WXREMOTE_TEST_SECRET")
        self.runner.timeout = 1800
        one = await self.execute("first\nsecond line")
        self.assertEqual(one["state"], "SUCCEEDED")
        two = await self.execute("second")
        three = await self.execute("#"+one["task_id"]+" recall")
        self.assertNotEqual(one["conversation_id"],two["conversation_id"])
        self.assertEqual(three["conversation_id"],one["conversation_id"])
        self.assertEqual(json.loads(self.store.get(three["result_ref"]))["text"],"first\nsecond line")
        calls = self.calls()
        self.assertEqual(calls[0]["argv"][10],"30m")
        self.assertEqual(calls[-1]["argv"][-2:],["--conversation",one["conversation_id"]])
        self.assertEqual(three["pid"],three["pgid"])
        self.assertTrue(three["start_identity"])
        self.assertEqual(three["deadline_ms"]-three["started_ms"],1800000)
        self.assertEqual(three["owner_epoch"],self.schedule.epoch)

    async def test_ack_unknown_not_admitted_until_echo(self):
        self.new("once",ack=False)
        self.assertIsNone(self.schedule.claim())
        ack = self.row("outbox")
        self.assertEqual(self.accept(ack,TimeoutError()),"UNKNOWN")
        self.assertIsNone(self.schedule.claim())
        self.ingest(self.store.get(ack["payload_ref"]).decode())
        turn = self.schedule.claim()
        self.assertIsNotNone(turn)
        await turn.execute()
        self.assertEqual(len(self.calls()),1)
        result = self.row("outbox")
        self.assertEqual(self.accept(result,TimeoutError()),"UNKNOWN")
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.row("turns")["state"],"SUCCEEDED")

    async def test_flood_and_uncertain_results(self):
        for text, state in [("flood","SUCCEEDED"),("fail","FAILED")]+[(s,"UNCERTAIN") for s in
                ("crash","bad-cwd","bad-mode","bad-model","missing-init","missing-result",
                 "tool-error","duplicate","secret","oversize","mismatch","exit-one")]:
            with self.subTest(text=text):
                row = await self.execute(text)
                self.assertEqual(row["state"],state)
                if text == "crash":
                    self.assertTrue(row["conversation_id"])
                    self.new("blocked")
                    self.assertIsNone(self.schedule.claim())
                    self.db.execute("UPDATE tasks SET state='CANCELLED' WHERE state='QUEUED'")
                # Manual inspection of this isolated fixture releases the held root.
                self.db.execute("UPDATE turns SET state='FAILED' WHERE state='UNCERTAIN'")

    async def test_no_new_session_on_resume_failure(self):
        one = await self.execute("first")
        bad = await self.execute("#"+one["task_id"]+" resume-fail")
        self.assertEqual(bad["state"],"UNCERTAIN")
        self.assertEqual(len(self.calls()),2)
        self.assertEqual(self.calls()[1]["cid"],one["conversation_id"])

    async def test_followup_opens_on_receipt_and_is_one_shot(self):
        one = await self.execute("follow")
        self.assertIsNone(self.store.task(one["task_id"])["focus_until_ms"])
        follow = self.row("outbox")
        self.accept(follow)
        self.assertEqual(self.store.task(one["task_id"])["focus_until_ms"],self.row("outbox")["accepted_ms"]+60000)
        two = await self.execute("recall")
        three = await self.execute("third")
        self.assertEqual(one["task_id"],two["task_id"])
        self.assertNotEqual(one["task_id"],three["task_id"])

    async def test_gate_no_raw_diagnostics(self):
        for text in ("deny","gate","permission"):
            turn = await self.execute(text)
            self.assertEqual(turn["state"],"WAITING_DESKTOP")
            gates = self.db.execute("SELECT * FROM outbox WHERE kind='GATE' AND turn_id=?",
                                    (turn["turn_id"],)).fetchall()
            self.assertEqual(len(gates),1)
            body = self.store.get(gates[0]["payload_ref"]).decode()
            self.assertTrue(body.startswith("[AG] "+turn["task_id"]+" 需要你回电脑确认安全授权，任务已暂停。"))
            self.assertNotIn("private",body)

    async def test_p3_only_structured_waits(self):
        for command,kind in [("question","needs_input"),("handoff","handoff")]:
            row = await self.execute(command)
            self.assertEqual(row["state"],"WAITING_USER")
            self.assertEqual(json.loads(self.store.get(row["result_ref"]))["kind"],kind)
            self.assertEqual(self.row("outbox")["kind"],"ACK")
        for value in ('{"kind":"handoff","version":0}', '{"kind":"needs_input"}',
                      '{"kind":"result","text":"ok","artifacts":[{"kind":"file","id":"../secret"}]}',
                      '{"kind":"result","text":"ok","followup":1}'):
            with self.assertRaises((KeyError,ValueError)):
                parse_output(value)

    async def test_paused_and_untrusted_worktree(self):
        task = self.new("blocked")
        self.ingest("/pause")
        self.assertIsNone(self.schedule.claim())
        self.ingest("/resume")
        self.db.execute("UPDATE tasks SET cwd='/' WHERE task_id=?", (task,))
        self.assertIsNone(self.schedule.claim())
        self.assertFalse(self.calls())
        with self.assertRaises(ValueError):
            Runner([self.m.root]).argv(None)

    async def test_two_roots_and_serialized_writers(self):
        first = self.new("slow")
        second = self.new("slow")
        third = self.new("slow")
        alias = self.m.root/"alias"
        alias.symlink_to(self.m.root)
        self.db.execute("UPDATE tasks SET cwd=? WHERE task_id=?", (str(alias),second))
        self.db.execute("UPDATE tasks SET cwd=?,workspace=? WHERE task_id=?",
                        (str(self.other),str(self.other),third))
        worker = asyncio.create_task(self.schedule.run())
        self.schedule.wake.set()
        try:
            await self.until(lambda: all(self.store.task(t)["conversation_id"] for t in (first,third)))
            self.assertEqual(self.store.task(second)["state"],"QUEUED")
            self.assertEqual(len(self.schedule.active),2)
            self.new("#"+first+" recall")
            self.schedule.wake.set()
            await self.until(lambda: self.db.execute("SELECT count(*) FROM turns WHERE state='SUCCEEDED'").fetchone()[0]==4)
            self.assertEqual(self.calls()[-1]["cid"],self.store.task(first)["conversation_id"])
        finally:
            await self.schedule.close()
            await worker
