"""Durable text queue. The event loop owns all writes, including late receipts."""
import hashlib
import json
import math
import time
import uuid

from . import protocol
from .wechat_client import IPCError


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


class Outbox:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.key = store.identity.key
        self.interval, self.limit = 3, 10
        self.cooldown = self.retry = 0.0

    def policy(self, interval, limit):
        if type(interval) is not int or type(limit) is not int:
            raise ValueError("invalid policy")
        self.interval = min(60, max(1, interval))
        self.limit = min(20, max(1, limit))

    def queue(self, logical_key, body, now, kind="CONTROL", task=None, turn=None,
              cause=None, decision=None, depends=None):
        priority = {"ACK": 0, "CONTROL": 1, "DECISION": 1, "GATE": 1,
                    "RESULT": 2, "FOLLOWUP": 2, "MEDIA": 3}[kind]
        if not self.db.in_transaction:
            raise RuntimeError("queue requires transaction")
        if task and not self.store.task(task):
            raise ValueError("unbound task")
        if not self.store.modes.permitted(task,kind,now):
            return None
        if turn and not self.db.execute("SELECT 1 FROM turns WHERE task_id=? AND turn_id=?",
                                        (task, turn)).fetchone():
            raise ValueError("unbound turn")
        parts = protocol.envelope(body, task)
        if kind == "MEDIA" and isinstance(body, dict):
            if not (task and turn and depends):
                raise ValueError("unbound attachment")
            parts = [(1, protocol.code("r", 7), json.dumps(body).encode())]
        for part, marker, payload in parts:
            out_id = uuid.uuid4().hex
            self.db.execute("""
                INSERT INTO outbox(out_id,account_id,chat_id,task_id,turn_id,decision_id,
                  cause_msg,logical_key,part,kind,priority,depends_on,marker,payload_ref,
                  payload_sha,payload_bytes,state,created_ms,due_ms)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?,?)""",
                (out_id, *self.key, task, turn, decision, cause, logical_key, part, kind,
                 priority, depends, marker, self.store.put(payload), digest(payload),
                 len(payload), now, now))
            depends = out_id
        return depends

    def _release(self, row, now):
        if row["decision_id"]:
            self.store.decisions.signal()
        if row["kind"] == "ACK":
            self.db.execute("""UPDATE turns SET state='QUEUED'
                WHERE turn_id=? AND state='ACK_PENDING' AND task_id IN
                  (SELECT task_id FROM tasks WHERE task_id=? AND cancel_ms IS NULL)""",
                (row["turn_id"], row["task_id"]))
            self.db.execute("""UPDATE tasks SET state='QUEUED', updated_ms=?
                WHERE task_id=? AND state='ACK_PENDING' AND cancel_ms IS NULL""",
                (now, row["task_id"]))
        elif row["kind"] == "FOLLOWUP":
            if not self.db.execute("SELECT 1 FROM outbox WHERE depends_on=? AND kind='FOLLOWUP'",
                                   (row["out_id"],)).fetchone():
                self.store.focus(row["task_id"], now)

    def _blocked_ack(self, row, now):
        """Same transaction as BLOCKED. Never touch a cancelled or started turn."""
        task = self.store.task(row["task_id"])
        if not task or task["cancel_ms"] is not None:
            return
        if row["decision_id"]:
            d = self.store.decisions.get(row["decision_id"])
            if (d and d["task_id"] == task["task_id"] and d["answer_msg"] == row["cause_msg"]
                    and d["state"] == "ANSWERED" and d["delivery_id"] is None and d["consumed_ms"] is None):
                self.store.decisions.stop(d["decision_id"], "UNCERTAIN")
                self.store.decisions.signal()
            return
        # A continuation can be waiting behind an executing/queued turn.
        # UNCERTAIN occupies one_live_turn, so skip only this unstarted input
        # when another turn still owns the task.
        sole = task["state"] == "ACK_PENDING" and not self.db.execute("""
            SELECT 1 FROM turns WHERE task_id=? AND turn_id<>?
            AND state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN','QUEUED','ACK_PENDING')""",
            (row["task_id"], row["turn_id"])).fetchone()
        changed = self.db.execute("""UPDATE turns SET state=? WHERE turn_id=? AND task_id=?
            AND state='ACK_PENDING'""", ("UNCERTAIN" if sole else "CANCELLED",
                                        row["turn_id"], row["task_id"])).rowcount
        if changed and sole:
            self.db.execute("""UPDATE tasks SET state='UNCERTAIN',updated_ms=?
                WHERE task_id=? AND cancel_ms IS NULL AND state='ACK_PENDING'""", (now,row["task_id"]))

    def recover_blocked_acks(self, now):
        # Existing ledgers may have committed BLOCKED without its dependent
        # state changes. There is no evidence authorizing a replay.
        rows = self.db.execute("""SELECT o.* FROM outbox o
            LEFT JOIN turns x ON x.turn_id=o.turn_id
            LEFT JOIN decisions d ON d.decision_id=o.decision_id
            WHERE o.account_id=? AND o.chat_id=? AND o.kind='ACK' AND o.state='BLOCKED'
            AND (x.state='ACK_PENDING' OR d.state='ANSWERED')""", self.key).fetchall()
        for row in rows:
            self._blocked_ack(row,now)

    def expire_acks(self, now):
        """Return the next local expiry even when offline or awaiting reauthentication."""
        pending = "account_id=? AND chat_id=? AND kind='ACK' AND state='PENDING'"
        earliest = "SELECT min(created_ms) FROM outbox WHERE "+pending
        oldest = self.db.execute(earliest,self.key).fetchone()[0]
        if oldest is None:
            return None
        if oldest+600000 > now:
            return (oldest+600000-now)/1000
        with self.store.transaction():
            rows = self.db.execute("SELECT * FROM outbox WHERE "+pending+" AND created_ms<=?",
                                   (*self.key,now-600000)).fetchall()
            for row in rows:
                self.db.execute("UPDATE outbox SET state='BLOCKED',error_code='expired' WHERE out_id=?",
                                (row["out_id"],))
                self._blocked_ack(row,now)
        oldest = self.db.execute(earliest,self.key).fetchone()[0]
        return None if oldest is None else (oldest+600000-now)/1000

    def resume_acks(self, epoch):
        # Called only after a fresh login and anchor proof. Never reuse a rejected credential.
        self.db.execute("""UPDATE outbox SET error_code=NULL WHERE account_id=? AND chat_id=?
            AND kind='ACK' AND state='PENDING' AND (error_code='503' OR
              (error_code='401' AND NOT EXISTS (SELECT 1 FROM attempts a
               WHERE a.out_id=outbox.out_id AND a.epoch=?)))""", (*self.key,epoch))

    def match(self, m, msg_id, now):
        """Return an exclusion disposition, or None for a possible human input."""
        text, raw = m["text"], m["raw_content"]
        protected = protocol.reserved(text) or protocol.reserved(raw)
        tag = protocol.MARKER.search(text) or protocol.MARKER.search(raw)
        row = self.db.execute("""SELECT * FROM outbox WHERE account_id=? AND chat_id=?
              AND (receipt_svr=? OR marker=?)""",
              (*self.key, m["svr_id"], tag[1] if tag else None)).fetchone()
        if row:
            exact = (m["svr_id"].isdigit() and int(m["svr_id"]) > 0
                     and self.store.identity.sender(m) and m["type"] == 1
                     and row["state"] in ("SENDING", "ACCEPTED", "UNKNOWN", "RECONCILED")
                     and row["echo_msg"] in (None, msg_id)
                     and row["receipt_svr"] in (None, m["svr_id"])
                     and (row["receipt_svr"] == m["svr_id"] or (
                         protected and tag and tag[1] == row["marker"]
                         and text == raw and digest(text.encode()) == row["payload_sha"])))
            if not exact:
                return "SUSPECT"
            self.db.execute("""UPDATE outbox SET state='RECONCILED',echo_msg=?,receipt_svr=?,
                accepted_ms=coalesce(accepted_ms,?) WHERE out_id=?""",
                (msg_id, m["svr_id"], now, row["out_id"]))
            if row["state"] in ("UNKNOWN", "SENDING"):
                self._release(row, now)
            return "ECHO"
        if tag:
            return "SUSPECT"
        if protected:
            return "ECHO"
        # A stripped envelope near an attempted send is ambiguous. Never use a
        # hash to deduplicate two human messages, or as proof of acceptance.
        if m["type"] == 1:
            ts = m["create_time"] * 1000
            for item in self.db.execute("""SELECT DISTINCT o.payload_ref FROM outbox o
                JOIN attempts a USING(out_id) WHERE o.account_id=? AND o.chat_id=?
                AND o.kind!='MEDIA' AND a.start_ms BETWEEN ? AND ?""", (*self.key, ts-120000, ts+5000)):
                sent = self.store.get(item[0]).decode()
                content = protocol.MARKER.sub("", sent).strip()
                if text.strip().replace("\r\n", "\n") in (
                        content[5:].strip().replace("\r\n", "\n"), sent[5:].strip()):
                    return "SUSPECT"
        return None

    def next(self, now, mono=None):
        """Return (record, delay seconds). None delay means wait for an event."""
        mono = time.monotonic() if mono is None else mono
        expiry = self.expire_acks(now)
        row = self.db.execute("""SELECT o.* FROM outbox o LEFT JOIN outbox p ON o.depends_on=p.out_id
            WHERE o.account_id=? AND o.chat_id=? AND o.state='PENDING'
            AND coalesce(o.error_code,'') NOT IN ('401','503')
            AND (o.depends_on IS NULL OR p.state IN ('ACCEPTED','RECONCILED'))
            ORDER BY o.priority,o.created_ms,o.rowid LIMIT 1""", self.key).fetchone()
        if not row:
            return None, expiry
        if not self.store.modes.permitted(row["task_id"],row["kind"],now):
            self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE out_id=?",(row["out_id"],))
            return None, 0
        stamps = self.db.execute("""SELECT o.chat_id,coalesce(a.finish_ms,a.start_ms) AS t
            FROM attempts a JOIN outbox o USING(out_id)
            WHERE a.outcome IN ('SENDING','ACCEPTED','UNKNOWN','RECONCILED')
            AND coalesce(a.finish_ms,a.start_ms)>? ORDER BY t""", (now-60000,)).fetchall()
        if row["created_ms"] > now or (stamps and stamps[-1]["t"] > now):
            return None, None  # wall clock went backwards, require a new external event
        due = row["due_ms"]
        for item in stamps:
            if item["chat_id"] == row["chat_id"]:
                due = max(due, item["t"] + self.interval*1000)
        slots = self.limit if row["priority"] == 0 else max(1, self.limit-math.ceil(self.limit/5))
        if len(stamps) >= slots:
            due = max(due, stamps[-slots]["t"] + 60000)
        retry = self.db.execute("SELECT MAX(retry_ms) FROM attempts").fetchone()[0]
        delay = max(0.0, (max(due, retry or 0)-now)/1000, self.cooldown-mono, self.retry-mono)
        if expiry is not None and expiry < delay:
            return None, expiry
        return row, delay

    def claim(self, row, now, epoch):
        with self.store.transaction():
            if not self.db.execute("""UPDATE outbox SET state='SENDING' WHERE out_id=?
                    AND state='PENDING' AND coalesce(error_code,'') NOT IN ('401','503')""",
                    (row["out_id"],)).rowcount:
                return None
            attempt = self.db.execute("SELECT count(*)+1 FROM attempts WHERE out_id=?",
                                      (row["out_id"],)).fetchone()[0]
            self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,NULL,'SENDING',NULL)",
                            (row["out_id"], attempt, epoch, now))
        return attempt

    def finish(self, row, attempt, now, error=None, mono=None):
        mono = time.monotonic() if mono is None else mono
        state, retry, reason = "ACCEPTED", None, None
        if error is not None:
            state, reason = "UNKNOWN", type(error).__name__
            if isinstance(error, IPCError):
                reason = str(error.status)
                if error.status == 429 and type(error.retry) is int and 1 <= error.retry <= 60:
                    retry = now + error.retry*1000
                    self.retry = mono + error.retry
                    limited = self.db.execute("SELECT 1 FROM attempts WHERE out_id=? AND retry_ms IS NOT NULL",
                                              (row["out_id"],)).fetchone()
                    state = "BLOCKED" if limited else "PENDING"
                elif row["kind"] == "ACK" and (error.status == 401 or
                        error.status == 503 and error.error in ("not_logged_in","bridge_not_ready","too_many_connections")):
                    state = "PENDING"  # gated by resume_acks, not an immediate retry
                elif error.status in (400, 401, 403, 429, 503):
                    state = "BLOCKED"
        with self.store.transaction():
            current = self.db.execute("SELECT state FROM outbox WHERE out_id=?", (row["out_id"],)).fetchone()[0]
            if current == "RECONCILED":
                state = current
            elif current == "SENDING":
                if (state == "PENDING" and row["kind"] == "ACK" and row["task_id"]
                        and self.store.task(row["task_id"])["cancel_ms"] is not None):
                    state = "CANCELLED"
                self.db.execute("""UPDATE outbox SET state=?, error_code=?, due_ms=?,
                    accepted_ms=? WHERE out_id=?""",
                    (state, reason, retry or now, now if state == "ACCEPTED" else None, row["out_id"]))
                if state == "ACCEPTED":
                    self._release(row, now)
                elif state == "BLOCKED" and row["kind"] == "ACK":
                    self._blocked_ack(row, now)
            if state in ("ACCEPTED", "UNKNOWN", "RECONCILED"):
                self.cooldown = mono + self.interval
            self.db.execute("""UPDATE attempts SET finish_ms=?, outcome=?, retry_ms=?
                WHERE out_id=? AND attempt=?""", (now, state, retry, row["out_id"], attempt))
        return state
