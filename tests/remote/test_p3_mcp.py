import asyncio
import json

from test_p3_socket import ApprovalRig, question
from remote.ask_server import encode


def rpc(method, rid=None, **params):
    obj = dict(jsonrpc="2.0",method=method,params=params)
    if rid is not None:
        obj["id"] = rid
    return encode(obj)


def start(version="2025-11-25"):
    return (rpc("initialize",1,protocolVersion=version,capabilities={},clientInfo=dict(name="test",version="1"))
            +rpc("notifications/initialized")+rpc("tools/list",2))


def call(**args):
    return rpc("tools/call",3,name="wx_ask",arguments=question(**args))


class MCPCases(ApprovalRig):
    async def test_stdio_initialize_and_unbound(self):
        code,(init,listed,reply) = await self.child(start("9999-01-01")+call(),mcp=True)
        self.assertEqual(code,0)
        self.assertEqual(init["result"]["protocolVersion"],"2025-11-25")
        tool, = listed["result"]["tools"]
        self.assertEqual(tool["name"],"wx_ask")
        self.assertEqual(set(tool["inputSchema"]["properties"]),set(question()))
        self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(reply["result"]["structuredContent"]["status"],"unauthorized")

    async def test_consent(self):
        await self.choice("1","answered")

    async def test_refusal(self):
        await self.choice("3","rejected")

    async def choice(self, selection, expected):
        turn = await self.live()
        process = asyncio.create_task(self.child(start()+call(),turn,mcp=True))
        await self.until(lambda: self.ledger.latest(turn.id))
        self.respond(self.ledger.latest(turn.id)["decision_id"],selection)
        rc,frames = await process
        self.assertEqual(rc,0)
        self.assertEqual([x["id"] for x in frames],[1,2,3])
        data = frames[-1]["result"]
        self.assertFalse(data["isError"])
        reply = data["structuredContent"]
        self.assertEqual(json.loads(data["content"][0]["text"]),reply)
        self.assertEqual(reply["status"],expected)
        self.assertEqual(reply["selected"],["1"] if selection=="1" else [])

    async def test_bad_lifecycle_protocol_and_args(self):
        batch = (call()+start("2025-06-18")+rpc("other",4)+call(turn_id="invented")
                 +rpc("tools/call",5,name="other")+call(options=[])+b'{"id":\n')
        _,frames = await self.child(batch,mcp=True)
        self.assertEqual([f["error"]["code"] for f in frames if "error" in f],
                         [-32002,-32601,-32602,-32602,-32602,-32700])
        self.assertEqual(frames[1]["result"]["protocolVersion"],"2025-06-18")
