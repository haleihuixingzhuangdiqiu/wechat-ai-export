import asyncio
import json
import os
import stat
import sys
from unittest.mock import patch

from mock_ipc import BASE
from test_p2_runner import Rig
from remote.ask_server import AskServer, EXITS, encode, peer, read, send
from remote.decisions import Conflict, business, wait_ms
from remote.store import exclusive, millis

CLI = BASE/"cli/wx-ask"
MCP = BASE/"integrations/antigravity/wx_ask_mcp.py"


def question(**kw):
    obj = dict(request_id="req-1",question="继续？",scope="临时目录",timeout_seconds=10,multiple=False,
               options=[dict(id="1",label="执行"),dict(id="2",label="跳过"),dict(id="3",label="停止",reject=True)])
    obj.update(kw)
    return obj


class ApprovalRig(Rig):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.m.lock = exclusive(self.m.runtime)
        self.m.lock.__enter__()
        self.runner.timeout,self.runner.grace = 40,.05
        self.bridge.tool_limit = 25
        await self.bridge.start_approvals()
        self.server = self.bridge.ask
        self.ledger = self.store.decisions
        self.clients = []

    async def asyncTearDown(self):
        for writer in self.clients:
            writer.close()
        await self.server.close()
        await super().asyncTearDown()

    async def live(self):
        self.new("hang")
        turn = self.schedule.claim()
        self.schedule.active[turn.id] = turn
        turn.worker = asyncio.create_task(turn.execute())
        await asyncio.wait_for(turn.initialized_event.wait(),3)
        return turn

    async def connect(self, turn):
        sock = await self.server.channel(turn)
        reader,writer = await asyncio.open_unix_connection(sock=sock)
        self.clients.append(writer)
        return reader,writer

    async def request(self, turn, **kw):
        r,w = await self.connect(turn)
        await send(w,dict(v=1,op="ask",**question(**kw)))
        pending = await read(r,2)
        self.assertEqual(pending["op"],"pending",pending)
        return pending["decision_id"],r,w

    def respond(self, did, selection="1", ack=True):
        q = self.row("outbox","decision_id=? AND kind='DECISION'",did)
        if q["state"]=="PENDING":
            self.accept(q)
        self.ingest("#"+did+" "+selection)
        if ack:
            ack_row = self.row("outbox")
            self.assertEqual(ack_row["kind"],"ACK")
            self.accept(ack_row)

    async def child(self, data, turn=None, mcp=False, env=None):
        sock = await self.server.channel(turn) if turn else None
        args = [str(MCP)] if mcp else [str(CLI),"--json"]
        options = {"HOME":str(self.m.root),**(env or {})}
        fds = ()
        if sock:
            options["WX_ASK_FD"] = str(sock.fileno())
            fds = (sock.fileno(),)
        try:
            p = await asyncio.create_subprocess_exec(sys.executable,"-B",*args,cwd=self.m.root,env=options,pass_fds=fds,
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        finally:
            if sock:
                sock.close()
        try:
            out,err = await asyncio.wait_for(p.communicate(data),5)
        finally:
            if p.returncode is None:
                p.kill()
                await p.wait()
        self.assertEqual(err,b"")
        values = [json.loads(line) for line in out.splitlines()]
        if not mcp:
            self.assertEqual(len(values),1)
            self.assertEqual(values[0]["op"],"result")
        return p.returncode,values


class SocketCases(ApprovalRig):
    async def test_named_or_sealed_pair_and_lock(self):
        self.assertEqual(stat.S_IMODE(self.m.runtime.stat().st_mode),0o700)
        if self.server.transport=="named":
            self.assertEqual(stat.S_IMODE(self.server.path.lstat().st_mode),0o600)
            with self.assertRaises(FileExistsError):
                await AskServer(self.bridge).start()
            reader,writer = await asyncio.open_unix_connection(str(self.server.path))
            await send(writer,dict(v=1,op="bind",grant="wrong"))
            self.assertEqual((await read(reader,2))["status"],"unauthorized")
            writer.close()
        else:
            self.assertEqual(self.server.transport,"socketpair")
            self.assertFalse(self.server.path.exists())
        with patch("remote.ask_server.holds_lock",return_value=False), self.assertRaises(PermissionError):
            await AskServer(self.bridge).start()
        await self.server.close()
        self.assertFalse(self.server.path.exists())
        self.server.path.write_text("foreign")
        with self.assertRaises(PermissionError):
            await AskServer(self.bridge).start()
        self.assertEqual(self.server.path.read_text(),"foreign")

    async def test_cli_answer_ack_gate_and_receipt(self):
        turn = await self.live()
        work = asyncio.create_task(self.child(encode(question()),turn))
        await self.until(lambda: self.ledger.latest(turn.id))
        d = self.ledger.latest(turn.id)
        self.respond(d["decision_id"],ack=False)
        self.assertFalse(work.done())
        self.assertEqual(self.ledger.get(d["decision_id"])["state"],"ANSWERED")
        self.accept(self.row("outbox"))
        code,(reply,) = await work
        self.assertEqual((code,reply["status"],reply["selected"]),(0,"answered",["1"]))
        self.assertEqual(self.ledger.latest(turn.id)["state"],"CONSUMED")
        self.assertIsNone(self.schedule.claim())

    async def test_multi_reject_mixed_and_invalid_ids(self):
        turn = await self.live()
        did,r,w = await self.request(turn,multiple=True)
        self.ingest("#"+did+" 1")
        self.assertEqual(self.ledger.get(did)["state"],"PENDING")
        self.accept(self.row("outbox","decision_id=?",did))
        for msg in ("#A000000 1","#T234567 1","#"+did+" 1,3","#"+did+" 4","#"+did+" 2,2"):
            self.ingest(msg)
            self.assertEqual(self.ledger.get(did)["state"],"PENDING")
        self.ingest("#"+did+" 1",is_self=False)
        self.respond(did,"1,2")
        reply = await read(r,2)
        self.assertEqual(reply["selected"],["1","2"])
        await send(w,dict(v=1,op="received",request_id="req-1",delivery_id=reply["delivery_id"]))
        await asyncio.wait_for(r.read(),2)
        self.assertEqual(self.ledger.get(did)["state"],"CONSUMED")
        self.ingest("#"+did+" 3")
        self.assertEqual(self.ledger.get(did)["selected_json"],'["1", "2"]')

    async def test_cli_rejection_and_no_callback(self):
        turn = await self.live()
        work = asyncio.create_task(self.child(encode(question()),turn))
        await self.until(lambda: self.ledger.latest(turn.id))
        self.respond(self.ledger.latest(turn.id)["decision_id"],"3")
        code,(reply,) = await work
        self.assertEqual((code,reply["status"],reply["selected"]),(2,"rejected",[]))
        self.assertIsNone(self.schedule.claim())

    async def test_request_replay_conflict_and_replacement(self):
        t = await self.live()
        first,r,_ = await self.request(t)
        with self.store.transaction():
            replay = self.ledger.register(t.id,question(),millis(),host_limit=25)
            self.assertEqual(first,replay["decision_id"])
            with self.assertRaises(Conflict):
                self.ledger.register(t.id,question(timeout_seconds=12),millis(),host_limit=25)
        code,(reply,) = await self.child(encode(question(scope="changed")),t)
        self.assertEqual((code,reply["status"]),(4,"conflict"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox WHERE kind='DECISION'").fetchone()[0],1)
        second,_,_ = await self.request(t,request_id="req-2")
        self.assertNotEqual(first,second)
        self.assertEqual((await read(r,2))["status"],"cancelled")
        self.assertEqual(self.ledger.get(second)["version"],2)
        self.assertEqual(self.ledger.get(first)["state"],"CANCELLED")
        self.ingest("#"+first+" 1")
        self.assertEqual(self.ledger.get(second)["state"],"PENDING")

    async def test_forgery_duplicate_unknown_and_limits(self):
        turn = await self.live()
        valid = dict(v=1,op="ask",**question())
        for raw in [encode(dict(valid,**{k:"fake"})) for k in
                    ("conversation_id","task_id","turn_id","version","extra")]+[
                    b'{"v":1,"op":"ask","v":1}\n', b"Z"*16384+b"\n",
                    encode(dict(valid,multiple=1)), encode(dict(valid,question="a"*501))]:
            r,w = await self.connect(turn)
            w.write(raw)
            await w.drain()
            self.assertEqual((await read(r,2))["status"],"unauthorized")
        self.assertIsNone(self.ledger.latest(turn.id))
        _,client = await self.connect(turn)
        with patch("remote.ask_server.os.getuid",return_value=-1):
            with self.assertRaises(PermissionError):
                peer(client.get_extra_info("socket"))
        self.db.execute("UPDATE tasks SET conversation_id=? WHERE task_id=?",("other",turn.task))
        r,w = await self.connect(turn)
        await send(w,valid)
        self.assertEqual((await read(r,2))["status"],"unauthorized")

    async def test_business_bounds_and_wait_budget(self):
        for obj in [question(question=""),question(scope="x"*301),question(options=[]),
                    question(options=[dict(id="1",label="a")]*2),
                    question(options=[dict(id=str(n),label="a") for n in range(9)]),
                    question(options=[dict(id="1",label="x"*81),dict(id="2",label="b")]),
                    question(default="1"),question(timeout_seconds=True),question(multiple="yes")]:
            with self.assertRaises((ValueError,TypeError,KeyError)):
                business(obj)
        self.assertEqual([wait_ms(*v) for v in [(90,80,60000),(90,30,60000),(180,300,900000),
            (5,None,90000),(60,60,10000),(1,60,90000)]],[50000,25000,120000,0,0,1000])

    async def test_cli_unbound_and_handoff_exit_codes(self):
        code,(reply,) = await self.child(encode(question()),env={"ANTIGRAVITY_CONVERSATION_ID":"fake",
                                                  "WX_TASK_ID":"forged","WX_ASK_FD":"98765"})
        self.assertEqual(code,4)
        self.assertIn(reply["status"],("unavailable","unauthorized"))
        self.assertEqual((await self.child(b'{"x":1,"x":2}\n'))[0],4)
        self.server.host_limit = None
        t = await self.live()
        code,(reply,) = await self.child(encode(question()),t)
        self.assertEqual((code,reply["status"],reply["selected"]),(3,"handoff",[]))
        self.assertEqual(self.ledger.latest(t.id)["route"],"HANDOFF")
        self.assertEqual(EXITS["expired"],3)
        self.assertEqual(EXITS["cancelled"],2)
