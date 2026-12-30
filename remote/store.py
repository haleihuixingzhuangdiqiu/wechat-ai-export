"""Single event-loop writer. No await is permitted inside a transaction."""
import fcntl
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import protocol
from .decisions import Decisions
from .modes import Modes
from .identity import Unverified, private_dir, server_id, validate_record
from .outbox import Outbox, digest


def millis():
    return time.time_ns() // 1000000


def secure_root(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir(root)
    if root.stat().st_mode & 0o077:
        raise Unverified("private runtime directory required")


_locks = {}


def holds_lock(root):
    entry = _locks.get(root)
    return bool(entry and entry[0] == os.getpid() and
                os.path.samestat(os.fstat(entry[1]), (root/"bridge.lock").lstat()))


@contextmanager
def exclusive(root, *, production=False):
    if root.resolve() == (Path.home()/".local/share/wxremote-bridge").resolve() and not production:
        raise Unverified("production runtime reserved for cutover")
    secure_root(root)
    fd = os.open(root/"bridge.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
            raise Unverified("unsafe lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _locks[root] = (os.getpid(), fd)
        yield
    finally:
        if _locks.get(root) == (os.getpid(), fd):
            del _locks[root]
        os.close(fd)


class Store:
    def __init__(self, root, identity, workspace):
        self.root, self.identity, self.workspace = root, identity, str(workspace)
        self.key = identity.key
        secure_root(root)
        self.objects = root/"objects"
        secure_root(self.objects)
        path = root/"state.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            item = Path(str(path) + suffix)
            if os.path.lexists(item):
                st = item.lstat()
                if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                        or st.st_uid != os.getuid() or st.st_mode & 0o077):
                    raise Unverified("insecure state file")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.outbox = Outbox(self)
        self.decisions = Decisions(self)
        try:
            self._initialize()
        except BaseException:
            self.db.close()
            raise
        self.modes = Modes(self)

    def _initialize(self):
        db = self.db
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            db.executescript(Path(__file__).with_name("schema.sql").read_text())
        elif version != 1:
            raise Unverified("unsupported state schema")
        db.executescript("PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL; PRAGMA busy_timeout=2000;")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise Unverified("WAL required")
        with self.transaction():
            db.execute("""INSERT OR IGNORE INTO sources(account_id,chat_id,bound_root,anchor_svr)
                        VALUES (?,?,?,?)""", (*self.key, str(self.identity.message_dir), self.identity.anchor_svr))
            source = self.source()
            if (source["bound_root"] != str(self.identity.message_dir)
                    or source["anchor_svr"] != self.identity.anchor_svr):
                raise Unverified("source binding changed")
            db.execute("UPDATE sources SET auth_state='UNVERIFIED'")
            db.execute("UPDATE tasks SET focus_until_ms=NULL")
            db.execute("UPDATE outbox SET state='UNKNOWN' WHERE state='SENDING'")
            db.execute("UPDATE attempts SET outcome='UNKNOWN',finish_ms=? WHERE outcome='SENDING'", (millis(),))
            for table in ("tasks", "turns"):
                db.execute(f"UPDATE {table} SET state='UNCERTAIN' WHERE state IN ('RUNNING','STOPPING','STARTING')")
            db.execute("""UPDATE decisions SET state='UNCERTAIN',route='HOLD' WHERE state='DELIVERING'
                OR (route IN ('SOCKET','HANDOFF') AND state IN ('PENDING','ANSWERED'))""")
            db.execute("""UPDATE tasks SET state='UNCERTAIN' WHERE state='WAITING_USER'
                          AND task_id IN (SELECT task_id FROM decisions WHERE state='UNCERTAIN')""")
            db.execute("""UPDATE outbox SET state='CANCELLED' WHERE kind='DECISION' AND state='PENDING'
                AND decision_id IN (SELECT decision_id FROM decisions WHERE route='HOLD')""")
            self.outbox.recover_blocked_acks(millis())
        self.prune(millis())

    def close(self):
        self.modes.close()
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def put(self, data):
        ref = uuid.uuid4().hex
        fd = os.open(self.objects/ref, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(fd)
        return ref

    def get(self, ref):
        if not re.fullmatch("[a-f0-9]{32}", ref):
            raise ValueError("invalid object reference")
        fd = os.open(self.objects/ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid()
                    or st.st_mode & 0o077):
                raise Unverified("unsafe object")
            return f.read()

    def prune(self, now):
        """Keep tombstones and all nonterminal content. Reclaim crash orphans too."""
        cutoff = now - 86400000
        keep = set()
        for sql in (
            """SELECT i.body_ref FROM inbox i LEFT JOIN turns t ON i.msg_id=t.input_msg
               WHERE i.seen_ms>=? OR (t.turn_id IS NOT NULL AND
               (t.exited_ms IS NULL OR t.exited_ms>=? OR t.state IN ('UNCERTAIN','WAITING_USER')))""",
            """SELECT payload_ref FROM outbox WHERE coalesce(accepted_ms,created_ms)>=?
               OR state NOT IN ('ACCEPTED','RECONCILED','CANCELLED','FAILED')""",
            """SELECT result_ref FROM turns WHERE exited_ms IS NULL OR exited_ms>=?
               OR state IN ('WAITING_USER','UNCERTAIN')""",
            """SELECT question_ref FROM decisions WHERE coalesce(consumed_ms,expires_ms)>=?
               OR state NOT IN ('CONSUMED','EXPIRED','REJECTED','CANCELLED')"""):
            keep.update(r[0] for r in self.db.execute(sql, (cutoff,)*sql.count("?")))
        keep.update(r[0] for r in self.db.execute("""SELECT relative_path FROM leases
            WHERE kind='object' AND (state!='RELEASED' OR not_before_ms>?)""", (now,)))
        for p in self.objects.iterdir():
            if p.name not in keep and re.fullmatch("[a-f0-9]{32}", p.name):
                p.unlink()
        for row in self.db.execute("SELECT * FROM leases WHERE state='RELEASED' AND not_before_ms<=?", (now,)):
            if row["kind"] == "object" and re.fullmatch("[a-f0-9]{32}", row["relative_path"]):
                self.db.execute("DELETE FROM leases WHERE batch=?", (row["batch"],))

    def next_expiry(self, now):
        """Only terminal objects with a concrete deadline can wake the janitor."""
        row = self.db.execute("""SELECT min(due) FROM (
            SELECT coalesce(accepted_ms,created_ms)+86400001 due FROM outbox
             WHERE state IN ('ACCEPTED','RECONCILED','CANCELLED','FAILED')
            UNION ALL SELECT exited_ms+86400001 FROM turns WHERE exited_ms IS NOT NULL
            UNION ALL SELECT coalesce(consumed_ms,expires_ms)+86400001 FROM decisions
             WHERE state IN ('CONSUMED','REJECTED','CANCELLED','EXPIRED')
            UNION ALL SELECT not_before_ms FROM leases WHERE state='RELEASED' AND kind='object'
        ) WHERE due>?""", (now,)).fetchone()
        return row[0]

    def source(self):
        return self.db.execute("SELECT * FROM sources WHERE account_id=? AND chat_id=?", self.key).fetchone()

    def task(self, task):
        return self.db.execute("SELECT * FROM tasks WHERE task_id=? AND account_id=? AND chat_id=?",
                               (task, *self.key)).fetchone()

    def set_auth(self, state, epoch=None):
        self.db.execute("UPDATE sources SET auth_state=?,epoch=? WHERE account_id=? AND chat_id=?",
                        (state, epoch, *self.key))
        if state != "ONLINE":
            self.focus(None, 0)

    def focus(self, task, now):
        self.db.execute("UPDATE tasks SET focus_until_ms=NULL WHERE account_id=? AND chat_id=?", self.key)
        if task:
            self.db.execute("""UPDATE tasks SET focus_until_ms=? WHERE task_id=? AND account_id=? AND chat_id=?
                AND cancel_ms IS NULL AND conversation_id IS NOT NULL AND state='SUCCEEDED'""",
                (now+60000, task, *self.key))

    def _active(self):
        # Keep execution uncertainty visible. A blocked pre-execution ACK
        # needs review but must not capture implicit followup or /cancel.
        return self.db.execute("""SELECT task_id FROM tasks WHERE account_id=? AND chat_id=?
            AND cancel_ms IS NULL AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED','TIMED_OUT')
            AND (state!='UNCERTAIN' OR EXISTS (SELECT 1 FROM turns x WHERE x.task_id=tasks.task_id
                AND x.state='UNCERTAIN' AND x.owner_epoch IS NOT NULL))""",
            self.key).fetchall()

    def _route(self, action, msg_id, now, recovery):
        db = self.db
        task = action.target
        if action.kind != "continue":
            candidate = db.execute("""SELECT task_id FROM tasks WHERE account_id=? AND chat_id=?
                AND focus_until_ms>? AND state='SUCCEEDED' AND conversation_id IS NOT NULL""",
                (*self.key, now)).fetchone()
            waiting = db.execute("""SELECT 1 FROM decisions d JOIN tasks t USING(task_id)
                WHERE account_id=? AND chat_id=? AND d.state IN ('PENDING','ANSWERED','DELIVERING')""",
                self.key).fetchone()
            if candidate and not self._active() and not waiting and not recovery:
                task = candidate[0]
        self.focus(None, now)
        if task:
            existing = self.task(task)
            if (not existing or not existing["conversation_id"] or existing["cancel_ms"]
                    or existing["state"] not in ("SUCCEEDED", "RUNNING", "QUEUED")):
                return "任务暂不可续接，请用 /tasks 核对任务号。"
            conv = existing["conversation_id"]
            if existing["state"] == "SUCCEEDED":
                db.execute("UPDATE tasks SET state='ACK_PENDING',updated_ms=? WHERE task_id=?", (now, task))
        else:
            task = protocol.code("T")
            while db.execute("SELECT 1 FROM tasks WHERE task_id=?", (task,)).fetchone():
                task = protocol.code("T")
            conv = None
            db.execute("""INSERT INTO tasks(task_id,account_id,chat_id,origin_msg,mode,cwd,workspace,
                model,state,created_ms,updated_ms) VALUES(?,?,?,?,'remote',?,?,
                'gemini-pro-orchestrator-neon','ACK_PENDING',?,?)""",
                (task, *self.key, msg_id, self.workspace, self.workspace, now, now))
        turn = uuid.uuid4().hex
        sequence = db.execute("SELECT coalesce(max(seq),0)+1 FROM turns WHERE task_id=?", (task,)).fetchone()[0]
        db.execute("""INSERT INTO turns(turn_id,task_id,seq,input_msg,conversation_id,state)
                     VALUES(?,?,?,?,?,'ACK_PENDING')""", (turn, task, sequence, msg_id, conv))
        queued = db.execute("SELECT count(*) FROM turns WHERE state IN ('ACK_PENDING','QUEUED')").fetchone()[0]
        if action.kind == "voice":
            ack = "已收到语音，等待识别。"
        elif action.kind == "image":
            ack = "已收到图片，正在查看…"
        else:
            ack = f"已收到，当前排队第 {queued} 位。"
        self.outbox.queue(f"ack/{msg_id}", ack, now, "ACK", task, turn, msg_id)
        return None

    def _handle(self, a, msg_id, now, recovery):
        src = self.source()
        if a.kind == "status":
            return f"{src['auth_state']}，暂停 {bool(src['paused'])}，离席 {(src['away_until_ms'] or 0)>now}，待办 {len(self._active())}。"
        if a.kind == "tasks":
            rows = self.db.execute("""SELECT task_id,state FROM tasks WHERE account_id=? AND chat_id=?
                                  ORDER BY updated_ms DESC,rowid DESC LIMIT 10""", self.key)
            return "\n".join(" ".join(r) for r in rows) or "暂无任务。"
        if a.kind in ("help","invalid"):
            return "直接发文字、图片或语音新建，#T任务号 续聊，#A审批号 选项。/status /tasks /cancel /away /pause /resume /help"
        if a.kind == "cancel":
            active = [r[0] for r in self._active()]
            task = a.target or (active[0] if len(active) == 1 else None)
            if task not in active:
                return "请指定可取消任务号。"+ " ".join(active[:10])
            if self.task(task)["state"] == "UNCERTAIN":
                return f"{task} 进程归属或退出状态未确认，请回电脑核查。"
            live = self.db.execute("SELECT 1 FROM turns WHERE task_id=? AND state IN ('RUNNING','STARTING','STOPPING','UNCERTAIN')",
                                   (task,)).fetchone()
            self.db.execute("UPDATE tasks SET cancel_ms=?,state=?,focus_until_ms=NULL WHERE task_id=?",
                            (now, "STOPPING" if live else "CANCELLED", task))
            self.db.execute("UPDATE turns SET state='CANCELLED' WHERE task_id=? AND state IN ('ACK_PENDING','QUEUED')", (task,))
            self.db.execute("""UPDATE decisions SET state='CANCELLED',route='HOLD' WHERE task_id=?
                              AND state IN ('PENDING','ANSWERED','DELIVERING')""", (task,))
            self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE task_id=? AND state='PENDING'", (task,))
            return f"{task} 已请求取消。"
        if a.kind in ("pause","resume"):
            self.focus(None, now)
            self.db.execute("UPDATE sources SET paused=? WHERE account_id=? AND chat_id=?",
                            (int(a.kind == "pause"), *self.key))
            return "已暂停。" if a.kind == "pause" else "已恢复。"
        if a.kind == "away":
            if src["paused"] and a.body != "0":
                return "已暂停。"
            expires = now + int(a.body)*1000 if int(a.body) else None
            self.modes.set_away(now,int(a.body))
            return "已开启离席。" if expires else "已关闭离席。"
        if src["paused"]:
            self.db.execute("UPDATE inbox SET disposition='IGNORED' WHERE msg_id=?", (msg_id,))
            return None
        if a.kind == "decision":
            return self.decisions.answer(a, msg_id, now)
        if a.kind in ("new", "continue", "voice", "image"):
            return self._route(a, msg_id, now, recovery)
        raise ValueError("unhandled action")

    def _observe(self, m, now, baseline):
        sid = server_id(m["svr_id"])
        shard, local = m.get("shard"), m["local_id"] or None
        if shard is not None and (not isinstance(shard, str) or not re.fullmatch(r"message_[0-9]+", shard)):
            raise ValueError("invalid shard")
        body_sha = digest(json.dumps([m["type"], m["text"], m["raw_content"]],
                                     ensure_ascii=False).encode())
        by_svr = self.db.execute("SELECT * FROM inbox WHERE account_id=? AND chat_id=? AND svr_id=?",
                                 (*self.key, sid)).fetchone()
        by_local = self.db.execute("""SELECT * FROM inbox WHERE account_id=? AND chat_id=?
                AND shard=? AND local_id=?""", (*self.key, shard, local)).fetchone()
        for item in (by_svr, by_local):
            if item and (item["body_sha"] != body_sha or item["sender_id"] != m["sender_id"]
                         or item["is_self"] != m["is_self"] or item["create_s"] != m["create_time"]
                         or (sid and item["svr_id"] not in (None, sid))
                         or (shard and item["shard"] not in (None, shard))
                         or (shard and item["shard"] and local and item["local_id"] not in (local, None))):
                return self._conflict(m, body_sha, now)
        if by_svr and by_local and by_svr["msg_id"] != by_local["msg_id"]:
            if by_local["disposition"] != "OBSERVED":
                return self._conflict(m, body_sha, now)
            self.db.execute("""UPDATE inbox SET disposition='MERGED',merged_into=?,shard=NULL,local_id=NULL
                               WHERE msg_id=?""", (by_svr["msg_id"], by_local["msg_id"]))
        existing = by_svr or by_local
        if existing:
            self.db.execute("""UPDATE inbox SET svr_id=coalesce(svr_id,?),shard=coalesce(shard,?),
                local_id=coalesce(local_id,?) WHERE msg_id=?""", (sid, shard, local, existing["msg_id"]))
            if existing["disposition"] != "OBSERVED" or not sid:
                return None
            return existing["msg_id"]
        if not sid and not shard:
            # No synthetic shard. This lookup limits observational duplicates only.
            observed = self.db.execute("""SELECT 1 FROM inbox WHERE account_id=? AND chat_id=?
                AND svr_id IS NULL AND shard IS NULL AND local_id IS ? AND create_s=?
                AND sort_seq=? AND body_sha=?""",
                (*self.key, local, m["create_time"], str(m["sort_seq"]), body_sha)).fetchone()
            if observed:
                return None
        if sid and not shard and local:
            # v1 has no shard. Only retire a unique, never-consumed observation.
            # Its weak attributes cannot suppress a second distinct server ID.
            candidates = self.db.execute("""SELECT msg_id FROM inbox WHERE account_id=? AND chat_id=?
                AND disposition='OBSERVED' AND svr_id IS NULL AND shard IS NULL
                AND local_id=? AND create_s=? AND sort_seq=? AND body_sha=?
                AND sender_id=? AND is_self=? LIMIT 2""",
                (*self.key, local, m["create_time"], str(m["sort_seq"]), body_sha,
                 m["sender_id"], m["is_self"])).fetchall()
            if len(candidates) == 1:
                mid = candidates[0][0]
                self.db.execute("UPDATE inbox SET svr_id=? WHERE msg_id=?", (sid, mid))
                return mid
        state = "BASELINE" if baseline else "OBSERVED"
        if m["svr_id"].startswith("-"):
            state = "QUARANTINE"
        mid = self.db.execute("""INSERT INTO inbox(account_id,chat_id,svr_id,shard,local_id,
            sort_seq,create_s,msg_type,sender_id,is_self,body_sha,disposition,seen_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (*self.key, sid, shard, local, str(m["sort_seq"]), m["create_time"], m["type"],
             m["sender_id"], m["is_self"], body_sha, state, now)).lastrowid
        return mid if sid and state == "OBSERVED" else None

    def _conflict(self, m, sha, now):
        # Keep the authoritative row intact. A conflict is never a new command.
        self.db.execute("""INSERT INTO inbox(account_id,chat_id,sort_seq,create_s,msg_type,sender_id,
            is_self,body_sha,disposition,seen_ms)
            SELECT ?,?,?,?,?,?,?,?,'QUARANTINE',? WHERE NOT EXISTS(
              SELECT 1 FROM inbox WHERE account_id=? AND chat_id=? AND body_sha=? AND create_s=?
              AND disposition='QUARANTINE')""",
            (*self.key, str(m["sort_seq"]), m["create_time"], m["type"], m["sender_id"],
             m["is_self"], sha, now, *self.key, sha, m["create_time"]))
        return None

    def ingest(self, rows, high, now, epoch, baseline=None, recovery=False, *, review=False, review_through=0):
        count, unstable = 0, False
        with self.transaction():
            src = self.source()
            if src["auth_state"] != "ONLINE" or src["epoch"] != epoch:
                raise Unverified("stale read")
            if (src["baseline_s"] is None) != (baseline is not None):
                raise ValueError("invalid baseline transition")
            frozen = baseline if baseline is not None else src["baseline_s"]
            for m in sorted(rows, key=lambda r: (r["create_time"], r["sort_seq"], r["local_id"])):
                validate_record(m)
                unstable |= m["svr_id"] == "0"
                mid = self._observe(m, now, baseline is not None)
                if mid is None:
                    continue
                count += 1
                state = self.outbox.match(m, mid, now)
                if (review or m["create_time"] <= review_through) and not state:
                    state = "QUARANTINE"
                action = protocol.parse(m, bool(src["voice_fence"]))
                if not state and (not self.identity.sender(m) or action.kind in ("echo", "reject")
                                  or not frozen < m["create_time"] <= now//1000
                                  or m["create_time"] < now//1000 - 600
                                  or (src["scan_hi_s"] or 0) > now//1000):
                    state = "QUARANTINE"
                if state:
                    self.db.execute("UPDATE inbox SET disposition=? WHERE msg_id=?", (state, mid))
                    continue
                ref = self.put(action.body.encode()) if action.kind in ("new","continue") else None
                self.db.execute("UPDATE inbox SET disposition='INPUT',body_ref=? WHERE msg_id=?", (ref, mid))
                response = self._handle(action, mid, now, recovery)
                if response:
                    self.outbox.queue(f"control/{mid}", response, now, cause=mid)
            mark = max(src["scan_hi_s"] or 0, min(high, now//1000))
            self.db.execute("""UPDATE sources SET baseline_s=?,scan_hi_s=?,
                gap_s=CASE WHEN gap_s<=? THEN NULL ELSE gap_s END
                WHERE account_id=? AND chat_id=?""", (frozen, mark, high, *self.key))
        self.decisions.signal()
        return count, unstable
