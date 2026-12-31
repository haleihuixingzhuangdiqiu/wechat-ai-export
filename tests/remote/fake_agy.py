"""Local standalone Neon protocol fixture. All state lives in the test worktree."""
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

MODEL = "gemini-pro-orchestrator-neon"


def emit(event, cid, **data):
    print(json.dumps(dict(event=event, conversation_id=cid, **data)), flush=True)


def main():
    cwd = Path.cwd()
    args = sys.argv[1:]
    assert cwd.is_relative_to(Path("/private/tmp")) and Path.home() == cwd
    assert os.getpid() == os.getpgid(0) == os.getsid(0)
    assert not any(k for k in os.environ if re.search("TOKEN|SECRET|PASSWORD|PROXY|ANTIGRAVITY", k))
    assert args[:10] == ["--model", MODEL,"--sandbox","--settings",
                         '{"agentMode":"","toolPermission":"request-review"}',
                         "--input-format","stream-json","--output-format","stream-json","--print-timeout"]
    assert re.fullmatch(r"\d+[ms]", args[10]) and args[11] == "--disable-slash-commands"
    rest = args[12:]
    while len(rest) >= 2 and rest[0] == "--add-dir":
        rest = rest[2:]
    assert len(rest) == 0 or (len(rest) == 2 and rest[0] == "--conversation")
    lines = sys.stdin.buffer.readlines()
    assert len(lines) == 1 and lines[0].endswith(b"\n")
    obj = json.loads(lines[0])
    prompt = obj["message"]["content"]
    assert obj == {"event":"user","message":{"content":prompt}}
    resume = len(rest) == 2
    cid = str(uuid.UUID(rest[1])) if resume else str(uuid.uuid4())
    memory = cwd/(cid+".memory")
    with (cwd/"calls.jsonl").open("a") as log:
        print(json.dumps(dict(cid=cid,prompt=prompt,argv=args,at=time.monotonic())), file=log)
    if prompt == "resume-fail" or resume and not memory.exists():
        return 2
    if not resume:
        memory.write_text(prompt)
    child = None
    if prompt in ("hang","tree","kill"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if prompt == "kill":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if prompt == "tree":
            child = subprocess.Popen(["/usr/bin/python3","-B","-c",
                "import time; print('ready', flush=True); time.sleep(8)"], stdout=subprocess.PIPE)
            assert child.stdout.readline() == b"ready\n"
            (cwd/"child.pid").write_text(str(child.pid))
            def reap(*args):
                child.wait(timeout=1)
                sys.exit(0)
            signal.signal(signal.SIGTERM, reap)
    init = dict(model=MODEL, permission_mode="request-review", cwd=str(cwd))
    if prompt == "bad-model":
        init["model"] = "other"
    if prompt == "bad-mode":
        init["permission_mode"] = "all"
    if prompt == "bad-cwd":
        init["cwd"] = "/"
    if prompt == "missing-init":
        return 0
    emit("init", cid, init=init)
    if prompt == "crash":
        return 42
    if prompt == "missing-result":
        return 0
    if prompt == "flood":
        sys.stderr.buffer.write(b"x"*3000000+b"\n")
        sys.stderr.flush()
    if prompt == "oversize":
        print("x"*1100000,flush=True)
    step = dict(conversation_id=cid, step_index=1,state="DONE",step_type="tool")
    if prompt == "tool-error":
        step["state"] = "ERROR"
    if prompt == "permission":
        step.update(tool_name="ask_permission",state="ACTIVE")
    print(json.dumps(dict(event="step_update",step_update=step)),flush=True)
    step.update(conversation_id=str(uuid.uuid4()),step_index=2,step_type="checkpoint")
    print(json.dumps(dict(event="step_update",step_update=step)),flush=True)
    if prompt == "deny":
        print("Tool private-data was soft-denied in headless mode", file=sys.stderr, flush=True)
    if prompt == "gate":
        emit("permission_request",cid,reason="private-data")
        emit("permission_request",cid,reason="more-private-data")
    if prompt in ("hang","kill","tree","gate"):
        time.sleep(8)
    if prompt == "slow":
        time.sleep(.35)
    answer = "OK "+prompt
    if prompt in ("socket-ask","socket-handoff","socket-drop"):
        fd = int(os.environ.pop("WX_ASK_FD"))
        cli = Path(__file__).resolve().parents[2]/"cli/wx-ask"
        data = dict(question="继续测试？",scope="临时目录",multiple=False,
                    options=[dict(id="1",label="同意"),dict(id="2",label="拒绝",reject=True)],
                    timeout_seconds=1 if prompt=="socket-handoff" else 15)
        proc = subprocess.run([sys.executable,"-B",str(cli),"--json"], pass_fds=(fd,),env={"WX_ASK_FD":str(fd)},
                              input=json.dumps(data).encode(),stdout=subprocess.PIPE,timeout=20)
        reply = json.loads(proc.stdout)
        with (cwd/"tool.jsonl").open("a") as log:
            print(json.dumps(reply),file=log)
        if reply["status"]=="handoff":
            answer = json.dumps(dict(kind="handoff",decision_id=reply["decision_id"],version=reply["version"]))
        elif reply["status"]=="answered":
            answer = "业务选择已收到"
        else:
            return 4
    if prompt.startswith("{") and "仅对此业务选择有效" in prompt:
        answer = "已完成本次业务选择"
    if prompt == "recall":
        answer = memory.read_text()
    if prompt == "follow":
        answer = json.dumps(dict(kind="result", text="补充一下", followup=True))
    if prompt == "long":
        answer = "汉"*5000
    if prompt == "question":
        answer = json.dumps(dict(kind="needs_input",question="继续？",scope="离线",multiple=False,
                                 options=[dict(id="1",label="是"),dict(id="2",label="否",reject=True)]))
    if prompt == "handoff":
        answer = json.dumps(dict(kind="handoff",decision_id="A234567",version=1))
    if prompt == "artifact":
        answer = json.dumps(dict(kind="result",text="附件",artifacts=[dict(kind="image",id="img")]))
    if prompt == "secret":
        answer = "token=do-not-export"
    result = dict(conversation_id=str(uuid.uuid4()) if prompt=="mismatch" else cid,
                  response=answer,status="FAILED" if prompt=="fail" else "SUCCESS")
    print(json.dumps(dict(event="result",result=result)),flush=True)
    if prompt == "duplicate":
        emit("result",cid,result=result)
    return 1 if prompt=="exit-one" else 0


if __name__ == "__main__":
    sys.exit(main())
