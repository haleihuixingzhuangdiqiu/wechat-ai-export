#!/usr/bin/python3 -B
"""Per-turn MCP adapter. A shared, unbound server cannot acquire a grant."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from remote.ask_server import MAX, ERRORS, ask, business, frame, encode

VERSIONS = ("2025-11-25","2025-06-18")
OPTION = dict(type="object", additionalProperties=False, required=["id","label"], properties={
    "id":dict(type="string",pattern="^[0-9]{1,12}$"),
    "label":dict(type="string",minLength=1,maxLength=80),
    "reject":dict(type="boolean")})
SCHEMA = dict(type="object",additionalProperties=False,
              required=["question","scope","options","multiple","timeout_seconds"],properties={
    "question":dict(type="string",minLength=1,maxLength=500),
    "scope":dict(type="string",minLength=1,maxLength=300),
    "options":dict(type="array",minItems=2,maxItems=8,items=OPTION),
    "multiple":dict(type="boolean"),
    "timeout_seconds":dict(type="integer",minimum=1,maximum=86400),
    "request_id":dict(type="string",pattern="^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,95}$")})
TOOL = dict(name="wx_ask",description="请求一次业务选择。不可替代系统或客户端授权。",inputSchema=SCHEMA)


def error(rid,code,message):
    return dict(jsonrpc="2.0",id=rid,error=dict(code=code,message=message))


class Server:
    stage = "new"

    def dispatch(self, req):
        rid = req.get("id")
        method = req.get("method")
        if (req.get("jsonrpc")!="2.0" or not isinstance(method,str)
                or "id" in req and type(rid) not in (str,int)):
            return error(None,-32600,"Invalid Request")
        params = req.get("params",{})
        if "id" not in req:
            if method=="notifications/initialized" and self.stage=="initializing" and isinstance(params,dict):
                self.stage = "ready"
            return
        if not isinstance(params,dict):
            return error(rid,-32602,"Invalid params")
        if method=="initialize":
            if (self.stage!="new" or not isinstance(params.get("protocolVersion"),str)
                    or not isinstance(params.get("capabilities"),dict)
                    or not isinstance(params.get("clientInfo"),dict)):
                return error(rid,-32602,"Invalid initialization")
            version = params["protocolVersion"]
            data = dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                        capabilities={"tools":{}},serverInfo=dict(name="wx-ask",version="1.0.0"))
            self.stage = "initializing"
        elif method=="ping":
            data = {}
        elif self.stage!="ready":
            return error(rid,-32002,"Not initialized")
        elif method=="tools/list":
            data = dict(tools=[TOOL])
        elif method=="tools/call":
            try:
                if params["name"]!="wx_ask" or set(params)-{"name","arguments","_meta"}:
                    raise ValueError()
                args = business(params["arguments"])
            except ERRORS:
                return error(rid,-32602,"Invalid tool or arguments")
            reply = asyncio.run(ask(args))
            data = dict(content=[dict(type="text",text=json.dumps(reply,ensure_ascii=False))],
                        structuredContent=reply,
                        isError=reply["status"] in ("unavailable","unauthorized","conflict","uncertain"))
        else:
            return error(rid,-32601,"Method not found")
        return dict(jsonrpc="2.0",id=rid,result=data)


def main():
    server = Server()
    while True:
        raw = sys.stdin.buffer.readline(MAX+1)
        if not raw:
            return
        try:
            response = server.dispatch(frame(raw))
            line = encode(response) if response else None
        except ERRORS:
            line = encode(error(None,-32700,"Parse error"))
        if line:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        if len(raw)>MAX:
            return


if __name__ == "__main__":
    main()
