import asyncio
import json

from test_p3_socket import ApprovalRig, question
from mock_ipc import BoundRunner
from remote.ask_server import read, send
from remote.daemon import Bridge
from remote.store import Store, millis
from remote.wechat_client import IPCError


class CallbackCases(ApprovalRig):
    async def direct(self):
        turn = await self.execute("question")
        self.assertEqual(turn["state"],"WAITING_USER")
        self.assertEqual(turn["exit_code"],0)
        d = self.ledger.latest(turn["turn_id"])
        self.assertEqual((d["route"],d["state"]),("CALLBACK","PENDING"))
        self.assertEqual(self.row("outbox")["decision_id"],d["decision_id"])
        return d

    def callbacks(self, did):
        return self.db.execute("SELECT count(*) FROM turns WHERE callback_id=?",(did,)).fetchone()[0]

    async def test_answer_ack_blocked_or_expired_freezes_and_wakes_waiters(self):
        for status in (403,None):
            d = await self.direct()
            did = d["decision_id"]
            self.respond(did,ack=False)
            ack = self.row("outbox")
            event = asyncio.Event()
            self.ledger.waiters.add(event)
            try:
                if status:
                    self.assertEqual(self.accept(ack,IPCError(status,{})),"BLOCKED")
                else:
                    self.box.next(ack["created_ms"]+600000)
                self.assertTrue(event.is_set())
            finally:
                self.ledger.waiters.discard(event)
            held = self.ledger.get(did)
            self.assertEqual((held["state"],held["route"]),("UNCERTAIN","HOLD"))
            self.assertIsNone(self.schedule.claim())
            self.assertEqual(self.callbacks(did),0)
            self.assertFalse(self.store._active())

    async def test_direct_exactly_once_and_release_slot(self):
        d = await self.direct()
        did = d["decision_id"]
        self.assertEqual((await self.execute("independent"))["state"],"SUCCEEDED")
        self.respond(did,ack=False)
        self.assertIsNone(self.schedule.claim())
        self.accept(self.row("outbox"))
        self.ingest("#"+did+" 1")
        next_turn = self.schedule.claim()
        self.assertEqual(next_turn.row["callback_id"],did)
        self.assertIsNone(self.schedule.claim())
        await next_turn.execute()
        self.assertEqual(self.ledger.get(did)["state"],"CONSUMED")
        self.assertEqual(self.store.task(d["task_id"])["state"],"SUCCEEDED")
        self.ingest("#"+did+" 1")
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.callbacks(did),1)
        self.assertEqual(len(self.calls()),3)
        call = self.calls()[-1]
        self.assertEqual(call["cid"],d["conversation_id"])
        self.assertEqual(json.loads(call["prompt"]),dict(question="继续？",scope="离线",version=1,
                          selected=[dict(id="1",label="是")],notice="仅对此业务选择有效"))
        self.assertNotIn(did,call["prompt"])

    async def test_wrong_task_pause_reject_and_expired(self):
        d = await self.direct()
        did = d["decision_id"]
        self.accept(self.row("outbox"))
        self.ingest("#"+d["task_id"]+" 1")
        self.ingest("/pause")
        self.ingest("#"+did+" 1")
        self.assertEqual(self.ledger.get(did)["state"],"PENDING")
        self.ingest("/resume")
        self.respond(did,"2")
        self.assertEqual(self.ledger.get(did)["state"],"REJECTED")
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.callbacks(did),0)
        second = await self.direct()
        self.accept(self.row("outbox"))
        self.db.execute("UPDATE decisions SET expires_ms=? WHERE decision_id=?",(millis(),second["decision_id"]))
        self.ingest("#"+second["decision_id"]+" 1")
        self.server.sync()
        self.assertEqual(self.ledger.get(second["decision_id"])["state"],"EXPIRED")
        self.assertIsNone(self.schedule.claim())

    async def test_text_queued_before_question_waits_for_callback(self):
        task = self.new("question")
        turn = self.schedule.claim()
        original = turn.initialized
        def queue_text(cid):
            original(cid)
            self.new("#"+task+" recall")
        turn.initialized = queue_text
        await turn.execute()
        d = self.ledger.latest(turn.id)
        self.assertIsNone(self.schedule.claim())
        self.respond(d["decision_id"])
        callback = self.schedule.claim()
        self.assertEqual(callback.row["callback_id"],d["decision_id"])
        await callback.execute()
        text = self.schedule.claim()
        self.assertIsNone(text.row["callback_id"])
        await text.execute()
        self.assertEqual(self.calls()[-1]["prompt"],"recall")
        self.assertEqual(len(self.calls()),3)

    async def test_away_shortened_and_task_deadline(self):
        turn = await self.live()
        now = millis()
        self.db.execute("UPDATE tasks SET mode='away' WHERE task_id=?",(turn.task,))
        self.db.execute("UPDATE sources SET away_until_ms=?",(now+30000,))
        with self.store.transaction():
            d = self.ledger.register(turn.id,question(),now,host_limit=25,task_expiry=now+10000)
        self.assertEqual(d["expires_ms"],now+10000)
        self.db.execute("UPDATE sources SET away_until_ms=?",(now+1000,))
        self.assertEqual(self.ledger.deadline(),now+1000)
        self.ingest("/away off")
        self.server.sync()
        self.assertEqual(self.ledger.latest(turn.id)["state"],"EXPIRED")

    async def test_paused_after_answer_and_cancel_late(self):
        d = await self.direct()
        self.respond(d["decision_id"])
        self.ingest("/pause")
        self.assertIsNone(self.schedule.claim())
        self.ingest("/resume")
        self.ingest("/cancel "+d["task_id"])
        self.ingest("#"+d["decision_id"]+" 1")
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.ledger.get(d["decision_id"])["state"],"CANCELLED")
        self.assertEqual(self.callbacks(d["decision_id"]),0)

    async def test_queued_callback_expiry_and_start_race(self):
        d = await self.direct()
        self.respond(d["decision_id"])
        with self.store.transaction():
            self.ledger.enqueue_callbacks(millis())
        self.db.execute("UPDATE decisions SET expires_ms=?",(millis(),))
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.row("turns")["state"],"CANCELLED")
        d = await self.direct()
        self.respond(d["decision_id"])
        turn = self.schedule.claim()
        self.ingest("/cancel "+turn.task)
        await turn.execute()
        self.assertEqual(self.row("turns")["state"],"CANCELLED")
        self.assertEqual(len(self.calls()),2)

    async def test_socket_wins_and_no_handoff_after_claim(self):
        t = await self.live()
        did,r,w = await self.request(t)
        self.respond(did)
        reply = await read(r,2)
        self.assertEqual(reply["status"],"answered")
        d = self.ledger.get(did)
        self.assertEqual(d["state"],"DELIVERING")
        self.assertIsNone(self.ledger.poll_socket(did,d["wait_until_ms"],True))
        await send(w,dict(v=1,op="received",request_id="req-1",delivery_id=reply["delivery_id"]))
        await asyncio.wait_for(r.read(),2)
        self.assertEqual(self.ledger.get(did)["state"],"CONSUMED")
        self.assertEqual(1+self.callbacks(did),1)

    async def test_handoff_wins_and_answer_during_exit(self):
        self.server.host_limit = None
        self.schedule.runner = BoundRunner([self.m.root],timeout=40,grace=.1,fake=True)
        self.new("socket-handoff")
        turn = self.schedule.claim()
        self.schedule.active[turn.id] = turn
        turn.worker = asyncio.create_task(turn.execute())
        await self.until(lambda: self.ledger.latest(turn.id) and self.ledger.latest(turn.id)["route"]=="HANDOFF")
        did = self.ledger.latest(turn.id)["decision_id"]
        self.respond(did)
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.callbacks(did),0)
        await turn.worker
        self.schedule.active.pop(turn.id)
        self.assertEqual(self.ledger.get(did)["route"],"CALLBACK")
        new = self.schedule.claim()
        await new.execute()
        self.assertIsNone(self.schedule.claim())
        tool = json.loads((self.m.root/"tool.jsonl").read_text())
        self.assertEqual(tool["status"],"handoff")
        self.assertEqual(int(tool["status"]=="answered")+self.callbacks(did),1)
        self.assertEqual(len(self.calls()),2)

    async def test_ack_cooldown_crossing_deadline(self):
        turn = await self.live()
        did,r,_ = await self.request(turn)
        self.respond(did,ack=False)
        self.db.execute("UPDATE decisions SET wait_until_ms=?",(millis(),))
        self.ledger.signal()
        result = await read(r,2)
        self.assertEqual(result["status"],"handoff")
        self.assertEqual(result["selected"],[])
        self.accept(self.row("outbox"))
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.ledger.get(did)["route"],"HANDOFF")
        self.assertEqual(self.callbacks(did),0)
        turn.cancel.set()
        await turn.worker
        self.assertEqual(self.ledger.get(did)["route"],"HOLD")

    async def test_expiry_at_exact_wait_boundary_has_priority(self):
        turn = await self.live()
        did,r,_ = await self.request(turn)
        self.respond(did)
        now = millis()
        self.db.execute("UPDATE decisions SET expires_ms=?,wait_until_ms=?",(now,now))
        self.assertIsNone(self.ledger.poll_socket(did,now,True))
        self.ledger.signal()
        self.assertEqual((await read(r,2))["status"],"expired")
        self.assertEqual(self.callbacks(did),0)

    async def test_written_without_receipt_is_held(self):
        turn = await self.live()
        did,r,w = await self.request(turn)
        self.respond(did)
        self.assertEqual((await read(r,2))["status"],"answered")
        w.close()
        await self.until(lambda: self.ledger.get(did)["state"]=="UNCERTAIN")
        self.assertEqual(self.ledger.get(did)["route"],"HOLD")
        self.assertEqual(self.callbacks(did),0)
        self.assertIsNone(self.schedule.claim())

    async def test_cancellation_after_write_blocks_late_receipt(self):
        turn = await self.live()
        did,r,w = await self.request(turn)
        self.respond(did)
        reply = await read(r,2)
        self.ingest("/cancel "+turn.task)
        await send(w,dict(v=1,op="received",request_id="req-1",delivery_id=reply["delivery_id"]))
        await asyncio.wait_for(r.read(),2)
        self.assertEqual(self.ledger.get(did)["state"],"CANCELLED")
        self.assertEqual(self.callbacks(did),0)

    async def test_abrupt_disconnect_before_delivery(self):
        turn = await self.live()
        did,_,w = await self.request(turn)
        w.close()
        await self.until(lambda: self.ledger.get(did)["state"]=="UNCERTAIN")
        self.assertEqual(self.ledger.get(did)["route"],"HOLD")
        self.assertIsNone(self.ledger.get(did)["delivery_id"])

    async def test_unknown_handoff_is_held(self):
        row = await self.execute("handoff")
        self.assertEqual(row["state"],"UNCERTAIN")
        self.assertIsNone(self.row("decisions"))
        self.assertIsNone(self.schedule.claim())

    async def restart(self):
        await self.server.close()
        await self.schedule.close()
        if self.bridge.cleanup_timer:
            self.bridge.cleanup_timer.cancel()
        self.store.close()
        self.store = self.m.store = Store(self.m.runtime,self.m.identity,self.m.root)
        self.db,self.box = self.store.db,self.store.outbox
        self.bridge = self.m.bridge = Bridge(self.store,None,self.m.factory,
            lambda: json.loads(self.m.policy_file.read_text()),True,runner=self.runner,tool_limit=25)
        self.schedule = self.bridge.scheduler
        await self.bridge.probe(0)
        await self.bridge.start_approvals()
        self.server,self.ledger = self.bridge.ask,self.store.decisions

    async def test_crash_after_commit_before_confirmation(self):
        d = await self.direct()
        self.respond(d["decision_id"])
        self.db.execute("UPDATE decisions SET route='SOCKET',state='DELIVERING',delivery_id='before-crash'")
        await self.restart()
        row = self.ledger.get(d["decision_id"])
        self.assertEqual((row["state"],row["route"]),("UNCERTAIN","HOLD"))
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(self.callbacks(d["decision_id"]),0)

    async def test_queued_recovery_same_turn_no_periodic_ipc(self):
        d = await self.direct()
        self.respond(d["decision_id"])
        with self.store.transaction():
            self.ledger.enqueue_callbacks(millis())
        queued = self.row("turns")["turn_id"]
        await self.restart()
        self.m.trace.clear()
        turn = self.schedule.claim()
        self.assertEqual(turn.id,queued)
        await turn.execute()
        self.assertEqual(self.callbacks(d["decision_id"]),1)
        self.assertIsNone(self.schedule.claim())
        self.assertFalse(self.m.trace)

    async def test_expiry_timer_without_wechat_ipc(self):
        d = await self.direct()
        self.m.trace.clear()
        self.db.execute("UPDATE decisions SET expires_ms=?",(millis()+50,))
        self.server.sync()
        await self.until(lambda: self.ledger.get(d["decision_id"])["state"]=="EXPIRED")
        self.assertEqual(self.m.trace,[])
