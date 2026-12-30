import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from mock_ipc import BASE, Ledger, message
from test_p4_deploy import fake_home
from remote.store import millis
from remote.agy_runner import Runner


class Modes(Ledger, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.ingest(message(1))
        self.turn = self.first("turns")
        self.cid = str(uuid.uuid4())
        self.db.execute("UPDATE tasks SET mode='desktop',conversation_id=?", (self.cid,))
        self.db.execute("DELETE FROM outbox")
        self.modes = self.store.modes

    def test_desktop_zero_and_only_registered_away(self):
        task,turn = self.turn["task_id"],self.turn["turn_id"]
        with self.store.transaction():
            for kind in ("ACK","RESULT","DECISION","GATE"):
                self.box.queue(kind,"private",self.now,kind,task,turn)
        self.assertEqual(self.count("outbox"),0)
        self.modes.register(self.cid,approved=False)
        self.modes.set_away(self.now)
        self.assertEqual(self.store.source()["away_until_ms"],self.now+7200000)
        self.modes.register(self.cid,approved=True)
        self.assertEqual(self.modes.mode("desktop",self.cid,self.now),"desktop")
        self.modes.set_away(self.now,86400)
        self.assertEqual(self.modes.mode("desktop",self.cid,self.now),"away")
        self.assertEqual(self.modes.mode("desktop",str(uuid.uuid4()),self.now),"desktop")
        self.assertEqual(self.modes.mode("desktop",self.cid,self.now+86400000),"desktop")
        self.assertEqual(self.modes.mode("remote",None,self.now),"remote")
        with self.assertRaises(ValueError):
            self.modes.set_away(self.now,86401)
        with self.store.transaction():
            self.box.queue("decision","choice",self.now,"DECISION",task,turn)
            self.box.queue("result","text",self.now,"RESULT",task,turn)
        self.assertEqual(self.count("outbox"),1)
        self.ingest(message(2,"/away off"))
        self.assertEqual(self.modes.mode("away",self.cid,self.now),"desktop")
        self.assertFalse(self.modes.permitted(task,"DECISION",self.now))

    def test_gate_once_and_no_sensitive_payload(self):
        self.db.execute("UPDATE tasks SET mode='remote'")
        with self.store.transaction():
            for _ in range(10):
                self.modes.gate(self.turn["task_id"],self.turn["turn_id"],self.now)
        row = self.first("outbox")
        self.assertEqual(self.count("outbox"),1)
        self.assertEqual(row["kind"],"GATE")
        self.assertTrue(self.store.get(row["payload_ref"]).decode().startswith(
            "[AG] "+self.turn["task_id"]+" 需要你回电脑确认安全授权，任务已暂停。"))

    def test_expiry_deadline_no_ipc(self):
        async def wait():
            class Dummy:
                writable,changed = asyncio.Event(),asyncio.Event()
                def dispatch(self):
                    pass
            self.db.execute("UPDATE sources SET away_until_ms=?", (millis()+50,))
            b = Dummy()
            self.modes.schedule(b)
            await asyncio.wait_for(b.changed.wait(),1)
            self.assertIsNone(self.store.source()["away_until_ms"])
        asyncio.run(wait())
        self.assertFalse(self.m.trace)

    def test_desktop_cannot_become_callback(self):
        self.db.execute("UPDATE tasks SET mode='away',state='RUNNING'")
        self.db.execute("UPDATE turns SET conversation_id=?,state='RUNNING',deadline_ms=?",
                        (self.cid,self.now+30000))
        self.modes.register(self.cid,approved=True)
        self.modes.set_away(self.now)
        data = dict(question="test",scope="local",multiple=False,timeout_seconds=20,
                    options=[dict(id="1",label="yes"),dict(id="2",label="no")])
        with self.store.transaction(),self.assertRaises(PermissionError):
            self.store.decisions.register(self.turn["turn_id"],data,self.now,callback=True)


class GateExit(unittest.IsolatedAsyncioTestCase):
    async def test_exit_race_requires_reaped_child_and_empty_group(self):
        with fake_home() as tmp:
            runner = Runner([tmp],fake=True)
            hooks = Mock()
            hooks.owns.return_value = True
            loop = asyncio.get_running_loop()
            for gone in (True,False):
                exited = loop.create_future()
                loop.call_soon(exited.set_result,0)
                with patch("remote.agy_runner.process_identity",return_value="birth"), \
                     patch("remote.agy_runner.os.killpg",side_effect=PermissionError()) as signal, \
                     patch("remote.agy_runner.group_gone",return_value=gone):
                    self.assertEqual(await runner.stop(123,"birth",exited,hooks),gone)
                    self.assertEqual(signal.call_count,1)


class Hook(unittest.TestCase):
    def test_nonblocking_no_approval_guards_preserved(self):
        with fake_home() as tmp:
            hooks = Path(tmp)/".gemini/config/hooks.json"
            hooks.parent.mkdir(parents=True)
            guards = ["icard-safety-guard","codex-review-guard","swarm-guard"]
            content = json.dumps(dict(hooks=guards))
            hooks.write_text(content)
            path = BASE/"integrations/antigravity/hook.py"
            rx,tx = socket.socketpair(type=socket.SOCK_DGRAM)
            with rx,tx:
                p = subprocess.run([sys.executable,"-B",path],cwd=tmp,
                         input=b'{"hook_event_name":"PreInvocation","secret":"hidden"}',
                         env=dict(HOME=tmp,WX_OBSERVER_FD=str(tx.fileno())),pass_fds=(tx.fileno(),),
                         capture_output=True,timeout=2,check=True)
                rx.settimeout(1)
                self.assertEqual(json.loads(rx.recv(1024)),{"event":"PreInvocation"})
                self.assertEqual((p.stdout,p.stderr),(b"",b""))
            with subprocess.Popen([sys.executable,"-B",path],cwd=tmp,env=dict(HOME=tmp),
                                  stdin=subprocess.PIPE,stdout=subprocess.PIPE) as proc:
                self.assertEqual(proc.wait(timeout=2),0)
                self.assertEqual(proc.stdout.read(),b"")
            self.assertEqual(hooks.read_text(),content)
