"""Run a real watcher plus a sealed temporary HTTP fixture; never a production client."""
import argparse
import asyncio
import ctypes
import json
import os
import time
from pathlib import Path

from mock_ipc import BIN, Mock, BoundRunner, message, recognized, voice_fixture
from remote.agy_runner import Runner, group_gone


def child_cpu(pid):
    # Darwin rusage_info_v0: uuid[16], user and system Mach absolute ticks.
    usage = (ctypes.c_uint64 * 12)()
    ratio = (ctypes.c_uint32 * 2)()
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    if lib.proc_pid_rusage(pid, 0, ctypes.byref(usage)):
        raise OSError(ctypes.get_errno(), "watcher CPU counters")
    if ctypes.CDLL(None).mach_timebase_info(ctypes.byref(ratio)):
        raise OSError("timebase unavailable")
    return (usage[2]+usage[3])*ratio[0]/ratio[1]/1e9


async def p2_faults(m, faults):
    db = m.store.db
    def current():
        return db.execute("SELECT * FROM turns ORDER BY rowid DESC LIMIT 1").fetchone()

    def calls():
        return [json.loads(line) for line in (m.root/"calls.jsonl").read_text().splitlines()]

    def state(target):
        return current() and current()["state"] == target

    m.push(message(45, "follow"))
    await m.until(lambda: db.execute("SELECT 1 FROM tasks WHERE focus_until_ms IS NOT NULL").fetchone())
    assert state("SUCCEEDED") and len(calls()) == 1
    assert "已收到" in m.sent[0] and "60 秒内可直接补充" in m.sent[1]
    cid = current()["conversation_id"]
    m.push(message(46, "recall"))
    await m.until(lambda: len(m.sent) >= 4, 6)
    assert state("SUCCEEDED") and current()["seq"] == 2 and current()["conversation_id"] == cid
    assert "follow" in m.sent[-1]
    if "runner" in faults:
        m.push(message(47, "deny"))
        await m.until(lambda: any("回电脑确认" in s for s in m.sent))
        assert state("WAITING_DESKTOP") and current()["conversation_id"] != cid
        assert sum("回电脑确认" in s for s in m.sent) == 1
        assert not any("private-data" in s for s in m.sent)
    if "media" in faults:
        m.tamper = voice_fixture
        m.push(message(51,"语音",type=34))
        await m.until(lambda: any("OK /cancel" in s for s in m.sent))
        assert state("SUCCEEDED") and len(m.voice_queries) == 1
        assert calls()[-1]["prompt"] == "/cancel"
        m.plans["send-media"].append((502, dict(error="ambiguous",ok=False)))
        m.push(message(48, "long"))
        await m.until(lambda: db.execute("SELECT 1 FROM outbox WHERE kind='MEDIA' AND state='UNKNOWN'").fetchone(), 6)
        assert state("SUCCEEDED") and m.counts["send-media"] == 1
        lease = db.execute("SELECT * FROM leases WHERE state='UNKNOWN'").fetchone()
        assert lease and (m.root/"wxheadless_uploads"/lease["relative_path"]).is_file()
    if "cancel" in faults:
        m.push(message(49, "tree"))
        await m.until(lambda: state("RUNNING") and current()["conversation_id"])
        task,pid = current()["task_id"],current()["pid"]
        m.push(message(50, "/cancel "+task))
        await m.until(lambda: state("CANCELLED"))
        assert group_gone(pid)
        await m.until(lambda: any("任务已取消" in s for s in m.sent))
    assert all(s.startswith("[AG] ") for s in m.sent)
    assert len(calls()) == 2+len(faults)+int("media" in faults)
    assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == len(calls())
    assert not list(m.stage.iterdir()) and not m.bridge.cleanups
    print(json.dumps(dict(through="p2",faults=sorted(faults),fake_calls=len(calls()),real_sends=0,
                          tasks=[r[0] for r in db.execute("SELECT state FROM tasks ORDER BY rowid")],
                          media_requests=m.counts["send-media"],voice_exports=len(m.voice_queries),trace=m.trace)))


async def p3_faults(m, args):
    def last():
        return m.store.db.execute("SELECT * FROM decisions ORDER BY rowid DESC LIMIT 1").fetchone()

    def records(name):
        path = m.root/(name+".jsonl")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    cases = {"socket":"socket-ask","handoff":"socket-handoff","restart":"question"}
    evidence = {}
    transport = m.bridge.ask.transport
    for n,(fault,body) in enumerate(cases.items()):
        if args.faults and fault not in args.faults:
            continue
        m.push(message(601+10*n,body))
        await m.until(lambda: last() and last()["decision_id"] not in evidence
                      and m.store.decisions.posted(last()), 7)
        d = last()
        did,task = d["decision_id"],d["task_id"]
        assert any("#"+did in line for line in m.sent)
        if fault=="handoff":
            await m.until(lambda: last()["route"]=="CALLBACK")
            assert last()["handoff_ms"] and not last()["delivery_id"]
        if fault=="restart":
            assert m.store.task(task)["state"]=="WAITING_USER"
            await m.stop_bridge()
            await m.run(args.watcher,runner=BoundRunner([m.root],fake=True,grace=.2),tool_limit=30)
            await asyncio.wait_for(m.bridge.ready.wait(),5)
            assert last()["decision_id"]==did and last()["state"]=="PENDING"
        m.push(message(602+10*n,"#"+did+" 1"))
        m.push(message(603+10*n,"#"+did+" 1"))
        await m.until(lambda: m.store.task(task)["state"]=="SUCCEEDED",7)
        assert last()["state"]=="CONSUMED"
        tools = sum(r["status"]=="answered" and r["decision_id"]==did for r in records("tool"))
        callbacks = sum(r["cid"]==d["conversation_id"] and "--conversation" in r["argv"]
                        for r in records("calls"))
        assert tools+callbacks==1 and tools==int(fault=="socket")
        assert m.store.db.execute("SELECT count(*) FROM turns WHERE callback_id=?",(did,)).fetchone()[0]==callbacks
        evidence[did] = dict(case=fault,tool_answers=tools,callback_starts=callbacks)
    assert all(line.startswith("[AG] ") for line in m.sent)
    assert not list(m.stage.iterdir()) and not m.bridge.cleanups
    print(json.dumps(dict(through="p3",unix=transport,results=list(evidence.values()),
                          fake_calls=len(records("calls")),real_sends=0)))


async def p4_faults(m,args):
    from scripts.remote_deploy import rollback_allowed, claim, lock_inode
    from test_p4_cutover import handover_fixture
    from remote.health import fallback
    from mock_ipc import write_json
    evidence = {}
    faults = args.faults or {"tcc","lock","rollback"}
    if "lock" in faults:
        lock = m.runtime/"bridge.lock"
        inode = lock_inode(lock)
        try:
            with claim(lock,inode):
                raise AssertionError("second consumer")
        except BlockingIOError:
            pass
        await asyncio.to_thread(handover_fixture,m.root)
        assert inode==lock_inode(lock)
        evidence["same_inode_handover"] = True
    if "rollback" in faults:
        db = m.runtime/"state.sqlite3"
        assert rollback_allowed(db)
        m.push(message(801,"交接测试"))
        await m.until(lambda:m.bridge.metrics["accepted"]==1)
        await m.until(lambda:m.store.db.execute("SELECT 1 FROM outbox WHERE state='RECONCILED'").fetchone())
        assert m.sent[0].startswith("[AG] ") and not rollback_allowed(db)
        evidence["legacy_rollback_blocked"] = True
    if "tcc" in faults:
        m.bridge.on_event("denied","all","watch_failed")
        m.trace.clear()
        for _ in range(5):
            m.bridge.on_event("dirty","message","vnode")
        await asyncio.sleep(.25)
        assert not m.trace and m.bridge.health()["access"]=="tcc_blocked"
        path = m.runtime/"launcher-health.json"
        write_json(path,dict(access="tcc_blocked",checked_at=int(time.time()),launch_id="fixture"))
        snap = fallback(m.runtime,True)
        assert snap["loaded"] and not snap["ready"] and snap["access"]=="tcc_blocked"
        evidence["blocked_requests"] = len(m.trace)
    print(json.dumps(dict(through="p4",real_sends=0,**evidence)))


async def smoke(args):
    m = Mock()
    try:
        p2,p3 = args.through=="p2",args.through=="p3"
        await m.start(upload=p2)
        m.rows.append(message(44, "旧消息"))
        runner = (BoundRunner if p3 else Runner)([m.root],fake=True,grace=.2) if p2 or p3 else None
        await m.run(args.watcher,runner=runner,tool_limit=30 if p3 else None,
                    media_options=dict(paired=True,recognize=recognized))
        await asyncio.wait_for(m.bridge.ready.wait(), 5)
        assert not m.sent
        pid = m.bridge.watch.process.pid
        m.counts.clear()
        m.trace.clear()
        start = time.monotonic()
        cpu, helper = time.process_time(), child_cpu(pid)
        # A single measurement interval, not a daemon wake-up or a request loop.
        await asyncio.sleep(args.idle_seconds)
        elapsed = time.monotonic()-start
        metrics = dict(seconds=round(elapsed,3), requests=sum(m.counts.values()),
                       python_cpu_s=round(time.process_time()-cpu,6),
                       watcher_cpu_s=round(child_cpu(pid)-helper,6))
        print(json.dumps(dict(transport=m.transport, watcher=m.bridge.coverage, idle=metrics)))
        if m.trace or m.task.done() or m.bridge.watch.restarts:
            raise AssertionError("not idle")
        if int(time.time()) <= m.store.source()["baseline_s"]:
            await asyncio.sleep(m.store.source()["baseline_s"]+1.01-time.time())
        if args.through=="p4":
            return await p4_faults(m,args)
        if p3:
            return await p3_faults(m,args)
        if p2:
            return await p2_faults(m,args.faults)
        m.push(message("9007199254740995"))
        await m.until(lambda: m.bridge.metrics["accepted"] == 1)
        await m.until(lambda: m.store.db.execute("SELECT state FROM outbox").fetchone()[0]=="RECONCILED")
        assert m.store.db.execute("SELECT count(*) FROM turns WHERE state='QUEUED'").fetchone()[0] == 1
        assert len(m.sent) == 1 and m.sent[0].startswith("[AG] ") and "已收到" in m.sent[0]
        assert not list(m.stage.iterdir())
        print(json.dumps(dict(ack=1, queued=1, echoed=1, real_sends=0,
                              cleanup_pending=len(m.bridge.cleanups), trace=m.trace)))
    finally:
        await m.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mock-only", required=True, action="store_true")
    parser.add_argument("--through", required=True, choices=["p1","p2","p3","p4"])
    parser.add_argument("--watcher", required=True, type=Path)
    parser.add_argument("--idle-seconds", type=float)
    parser.add_argument("--faults",default="")
    options = parser.parse_args()
    if options.idle_seconds is None:
        options.idle_seconds = 1800 if options.through=="p1" else 1
    options.faults = set(options.faults.split(",")) if options.faults else set()
    allowed = {"p1":set(),"p2":{"runner","media","cancel"},"p3":{"socket","handoff","restart"},
               "p4":{"tcc","lock","rollback"}}
    if not options.faults <= allowed[options.through]:
        parser.error("unsupported fault set")
    if (options.watcher.resolve() != BIN or options.watcher.is_symlink()
            or not 0 <= options.idle_seconds <= 86400):
        parser.error("only the built watcher and a bounded idle interval are accepted")
    os.environ["WXREMOTE_TEST_ONLY"] = "1"
    os.umask(0o077)
    asyncio.run(smoke(options))
