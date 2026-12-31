import asyncio
import os
import signal
from unittest.mock import patch

from test_p2_runner import Rig
from remote.agy_runner import group_gone
from remote.store import Store


class CancelCases(Rig):
    async def test_group_cancel_reaps_child_and_only_one_stall(self):
        self.schedule.stall = .25
        task = self.new("tree")
        worker = asyncio.create_task(self.schedule.run())
        self.schedule.wake.set()
        try:
            await self.until(lambda: self.row("turns")["conversation_id"] and
                             self.row("outbox","logical_key LIKE 'stall/%'"))
            turn = self.row("turns")
            child = int((self.m.root/"child.pid").read_text())
            self.assertEqual(os.getpgid(child),turn["pgid"])
            self.ingest("/cancel "+task)
            self.schedule.wake.set()
            await self.until(lambda: self.store.task(task)["state"]=="CANCELLED")
            self.assertTrue(group_gone(turn["pid"]))
            with self.assertRaises(ProcessLookupError):
                os.kill(child,0)
            self.assertEqual(self.db.execute("SELECT count(*) FROM outbox WHERE logical_key LIKE 'stall/%'").fetchone()[0],1)
            self.assertIsNone(self.schedule.claim())
        finally:
            await self.schedule.close()
            await worker

    async def test_timeout_escalates_through_kill(self):
        self.runner.timeout = .65
        with patch("remote.agy_runner.os.killpg", wraps=os.killpg) as kill:
            turn = await self.execute("kill")
        signals = [args[1] for args,kw in kill.call_args_list if args[1]]
        self.assertEqual(signals,[signal.SIGINT,signal.SIGTERM,signal.SIGKILL])
        self.assertEqual(turn["state"],"TIMED_OUT")
        self.assertEqual(turn["exit_code"],-signal.SIGKILL)
        self.assertTrue(group_gone(turn["pgid"]))

    async def test_cancel_before_spawn_and_after_pid_registration(self):
        task = self.new("never")
        turn = self.schedule.claim()
        self.ingest("/cancel "+task)
        await turn.execute()
        self.assertEqual(self.row("turns")["state"],"CANCELLED")
        task = self.new("never")
        turn = self.schedule.claim()
        started = turn.started
        def race(pid,identity):
            started(pid,identity)
            self.ingest("/cancel "+task)
        turn.started = race
        await turn.execute()
        self.assertEqual(self.row("turns")["state"],"CANCELLED")
        self.assertFalse(self.calls())

    async def test_unverified_group_is_never_signalled(self):
        self.new("slow")
        turn = self.schedule.claim()
        execution = asyncio.create_task(turn.execute())
        await self.until(lambda: self.row("turns")["conversation_id"])
        self.db.execute("UPDATE turns SET start_identity='stale'")
        with patch("remote.agy_runner.os.killpg",wraps=os.killpg) as kill:
            turn.cancel.set()
            await execution
            self.assertFalse([c for c in kill.call_args_list if c.args[1]])
        self.assertEqual(self.row("turns")["state"],"UNCERTAIN")
        self.assertIsNone(self.row("turns")["exited_ms"])
        self.new("blocked")
        self.assertIsNone(self.schedule.claim())

    async def test_restart_keeps_uncertain_writer(self):
        self.new("held")
        turn = self.schedule.claim()
        self.new("another")
        self.store.close()
        self.store = self.m.store = Store(self.m.runtime,self.m.identity,self.m.root)
        self.db = self.store.db
        self.assertEqual(self.store.task(turn.task)["state"],"UNCERTAIN")
        self.assertEqual(self.row("turns","task_id=?",turn.task)["write_root"],str(self.m.root))
        self.assertFalse(self.calls())
        self.assertEqual(self.db.execute("SELECT count(*) FROM turns WHERE state='QUEUED'").fetchone()[0],1)
