"""SQLite is the arbiter for both delivery paths. No I/O awaits in transactions."""
import json
import re
import uuid

from . import protocol
from .agy_runner import parse_output, session

DAY = 86400000
FIELDS = {"request_id", "question", "scope", "options", "multiple", "timeout_seconds"}
OPEN = ("PENDING", "ANSWERED")
SENT = ("ACCEPTED", "RECONCILED")


class Conflict(ValueError):
    pass


def business(obj):
    if (not isinstance(obj, dict) or set(obj)-FIELDS or FIELDS-set(obj)-{"request_id"}
            or type(obj["timeout_seconds"]) is not int or not 1 <= obj["timeout_seconds"] <= 86400):
        raise ValueError("invalid business fields")
    rid = obj.get("request_id", uuid.uuid4().hex)
    if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,95}", rid):
        raise ValueError("invalid request id")
    body = {k:obj[k] for k in ("question","scope","options","multiple")}
    parse_output(json.dumps(dict(body,kind="needs_input"),ensure_ascii=False))
    for value in [body["question"],body["scope"],*(o["label"] for o in body["options"])]:
        if any(not ch.isprintable() for ch in value):
            raise ValueError("control character")
    return dict(body,request_id=rid,timeout_seconds=obj["timeout_seconds"])


def wait_ms(request, host_limit, remaining):
    if type(host_limit) not in (int,float) or not 5 < host_limit <= 86400:
        return 0
    return max(0, min(1000*request,120000,int((host_limit-5)*1000),remaining-10000))


class Decisions:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.waiters = set()

    def signal(self):
        for event in self.waiters:
            event.set()

    def get(self, did):
        return self.db.execute("SELECT * FROM decisions WHERE decision_id=?", (did,)).fetchone()

    def latest(self, turn):
        return self.db.execute("SELECT * FROM decisions WHERE turn_id=? ORDER BY version DESC LIMIT 1",
                               (turn,)).fetchone()

    def binding(self, turn):
        return self.db.execute("""SELECT x.*, t.mode,t.cancel_ms,t.state AS task_state,s.away_until_ms
              FROM turns x JOIN tasks t USING(task_id) JOIN sources s USING(account_id,chat_id)
              WHERE x.turn_id=? AND t.account_id=? AND t.chat_id=? AND x.conversation_id=t.conversation_id""",
              (turn,*self.store.key)).fetchone()

    def stop(self, did, state):
        if state not in ("EXPIRED","CANCELLED","UNCERTAIN"):
            raise ValueError("invalid stop")
        self.db.execute("""UPDATE decisions SET state=?,route='HOLD' WHERE decision_id=?
                           AND state IN ('PENDING','ANSWERED','DELIVERING')""",(state,did))
        self.db.execute("""UPDATE outbox SET state='CANCELLED' WHERE decision_id=?
                           AND kind='DECISION' AND state='PENDING'""",(did,))
        self.db.execute("""UPDATE tasks SET state=? WHERE state='WAITING_USER' AND task_id IN
                       (SELECT task_id FROM decisions WHERE decision_id=? AND state=?)""",
                        ("UNCERTAIN" if state=="UNCERTAIN" else "CANCELLED",did,state))

    def register(self, turn, request, now, *, callback=False, host_limit=None, task_expiry=None):
        if not self.db.in_transaction:
            raise RuntimeError("transaction required")
        b = self.binding(turn)
        if (not b or b["cancel_ms"] is not None or b["state"]!="RUNNING"
                or b["task_state"]!="RUNNING" or not b["deadline_ms"]):
            raise PermissionError("not an active turn")
        cid = session(b["conversation_id"])
        data = business(request)
        prior = self.db.execute("SELECT * FROM decisions WHERE request_id=?", (data["request_id"],)).fetchone()
        if prior:
            if (prior["turn_id"] != turn or prior["conversation_id"] != cid
                    or prior["task_id"] != b["task_id"]
                    or json.loads(self.store.get(prior["question_ref"])) != data):
                raise Conflict("request id reused")
            return prior
        expires = min(now+DAY, task_expiry if task_expiry is not None else now+DAY)
        if b["mode"] == "away":
            expires = min(expires, b["away_until_ms"] or 0)
        if expires <= now or (callback and b["mode"] != "remote"):
            raise PermissionError("expired or not resumable")
        old = self.latest(turn)
        version = self.db.execute("SELECT coalesce(max(version),0)+1 FROM decisions WHERE task_id=?",
                                  (b["task_id"],)).fetchone()[0]
        if old:
            if callback or old["route"]!="SOCKET" or old["state"] not in ("PENDING","CONSUMED"):
                raise Conflict("decision already in progress or final")
            if old["state"]=="PENDING":
                self.stop(old["decision_id"],"CANCELLED")
        did = protocol.code("A")
        while self.get(did):
            did = protocol.code("A")
        deadline = None if callback else now+wait_ms(data["timeout_seconds"],host_limit,b["deadline_ms"]-now)
        ref = self.store.put(json.dumps(data,ensure_ascii=False).encode())
        self.db.execute("""INSERT INTO decisions(decision_id,request_id,task_id,turn_id,conversation_id,
            version,question_ref,options_json,multiple,route,state,wait_until_ms,expires_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,'PENDING',?,?)""",
            (did,data["request_id"],b["task_id"],turn,cid,version,ref,
             json.dumps(data["options"]),int(data["multiple"]),"CALLBACK" if callback else "SOCKET",deadline,expires))
        choices = "多选，逗号分隔" if data["multiple"] else "单选"
        lines = [f"{did} 第 {version} 版（{choices}）",data["question"],"范围 "+data["scope"]]
        lines.extend(o["id"]+" "+o["label"]+("（拒绝）" if o.get("reject") else "") for o in data["options"])
        lines.append(f"回复 #{did} 选项编号。仅对此业务选择有效。")
        self.store.outbox.queue(f"decision/{did}/{version}","\n".join(lines),now,"DECISION",
                                b["task_id"],turn,decision=did)
        return self.get(did)

    def posted(self, row):
        parts = self.db.execute("""SELECT state FROM outbox WHERE decision_id=? AND task_id=?
             AND turn_id=? AND account_id=? AND chat_id=? AND kind='DECISION'""",
             (row["decision_id"],row["task_id"],row["turn_id"],*self.store.key)).fetchall()
        return bool(parts) and all(p[0] in SENT for p in parts)

    def answer(self, a, msg, now):
        row = self.get(a.target)
        b = self.binding(row["turn_id"]) if row else None
        invalid = "审批不存在或已失效。"
        if (not b or row["state"]!="PENDING" or row["route"]=="HOLD" or row["expires_ms"]<=now
                or b["cancel_ms"] is not None or row["conversation_id"]!=b["conversation_id"]
                or self.latest(row["turn_id"])["decision_id"]!=a.target or not self.posted(row)
                or b["mode"]=="away" and (b["away_until_ms"] or 0)<=now):
            return invalid
        src = self.store.source()
        if (src["paused"] or src["auth_state"]!="ONLINE" or not self.db.execute(
                """SELECT 1 FROM inbox WHERE msg_id=? AND account_id=? AND chat_id=? AND sender_id=?
                   AND (is_self=1 OR chat_id=account_id) AND msg_type=1 AND disposition='INPUT' AND svr_id IS NOT NULL""",
                (msg,*self.store.key,self.store.identity.account)).fetchone()):
            return invalid
        options = {o["id"]:o for o in json.loads(row["options_json"])}
        ids = a.body.split(",")
        if not set(ids)<=options.keys() or len(ids)!=len(set(ids)):
            return "选项无效。"
        reject = any(options[i].get("reject") for i in ids)
        if len(ids)>1 and (not row["multiple"] or reject):
            return "此选项不可多选。"
        if not self.db.execute("""UPDATE decisions SET state=?,answer_msg=?,selected_json=?
                    WHERE decision_id=? AND version=? AND state='PENDING' AND expires_ms>?""",
                ("REJECTED" if reject else "ANSWERED",msg,json.dumps(ids),a.target,row["version"],now)).rowcount:
            return invalid
        if reject and row["route"]=="CALLBACK":
            self.db.execute("UPDATE tasks SET state='CANCELLED',updated_ms=? WHERE task_id=? AND state='WAITING_USER'",
                            (now,row["task_id"]))
        self.store.outbox.queue(f"ack/{msg}","已拒绝。" if reject else "已收到选择。",now,"ACK",
                                task=row["task_id"],cause=msg,decision=a.target)
        return None

    def acknowledged(self, row):
        return bool(self.db.execute("""SELECT 1 FROM outbox o JOIN inbox i ON i.msg_id=o.cause_msg
             AND o.account_id=i.account_id AND o.chat_id=i.chat_id WHERE o.decision_id=? AND o.task_id=?
             AND o.account_id=? AND o.chat_id=? AND i.sender_id=i.account_id
             AND (i.is_self=1 OR i.chat_id=i.account_id)
             AND i.msg_type=1 AND i.disposition='INPUT' AND i.msg_id=? AND o.kind='ACK'
             AND o.state IN ('ACCEPTED','RECONCILED')""",
             (row["decision_id"],row["task_id"],*self.store.key,row["answer_msg"])).fetchone())

    def poll_socket(self, did, now, ready):
        """Called only on a wake or deadline. The transaction ends before a frame is written."""
        with self.store.transaction():
            d = self.get(did)
            b = self.binding(d["turn_id"])
            if d["state"] not in OPEN or d["route"]!="SOCKET":
                return None
            if (not b or b["conversation_id"]!=d["conversation_id"] or b["state"]!="RUNNING"
                    or b["task_state"]!="RUNNING" or b["cancel_ms"] is not None
                    or self.latest(d["turn_id"])["decision_id"]!=did):
                self.stop(did,"UNCERTAIN")
                return None
            if (d["expires_ms"]<=now or not self.store.modes.permitted(d["task_id"],"DECISION",now)
                    or b["mode"]=="away" and (b["away_until_ms"] or 0)<=now):
                self.stop(did,"EXPIRED")
                return None
            if now>=d["wait_until_ms"]:
                if b["mode"]!="remote":
                    self.stop(did,"UNCERTAIN")
                    return "timeout"
                if self.db.execute("""UPDATE decisions SET route='HANDOFF',handoff_ms=?
                    WHERE decision_id=? AND route='SOCKET' AND state IN ('PENDING','ANSWERED')
                    AND delivery_id IS NULL""",(now,did)).rowcount:
                    return "handoff"
            elif ready and d["state"]=="ANSWERED" and self.acknowledged(d):
                if self.db.execute("""UPDATE decisions SET state='DELIVERING',delivery_id=?
                           WHERE decision_id=? AND route='SOCKET' AND state='ANSWERED'
                           AND delivery_id IS NULL""",(uuid.uuid4().hex,did)).rowcount:
                    return "answered"
        return None

    def received(self, did, delivery, now):
        with self.store.transaction():
            return bool(self.db.execute("""UPDATE decisions SET state='CONSUMED',consumed_ms=?
               WHERE decision_id=? AND delivery_id=? AND route='SOCKET' AND state='DELIVERING'
               AND task_id IN (SELECT task_id FROM tasks WHERE cancel_ms IS NULL)""",
               (now,did,delivery)).rowcount)

    def finish(self, turn, outcome, now):
        """Within Turn.finish, after wait() and process group verification."""
        old = self.latest(turn)
        if old and old["state"]=="UNCERTAIN":
            return "UNCERTAIN"
        if old and old["state"] in ("REJECTED","EXPIRED","CANCELLED"):
            return "CANCELLED" if outcome.state!="UNCERTAIN" else "UNCERTAIN"
        if outcome.state=="WAITING_USER" and outcome.code==0:
            data = outcome.output
            if data["kind"]=="needs_input" and not old:
                question = {k:v for k,v in data.items() if k!="kind"}
                try:
                    self.register(turn,dict(question,request_id="cli-"+turn,timeout_seconds=120),
                                  now,callback=True)
                except (KeyError,TypeError,ValueError,PermissionError):
                    return "UNCERTAIN"
                return "WAITING_USER"
            if (data["kind"]=="handoff" and old and old["route"]=="HANDOFF"
                    and old["decision_id"]==data["decision_id"] and old["version"]==data["version"]
                    and old["state"] in OPEN and old["delivery_id"] is None):
                b = self.binding(turn)
                if (b and b["mode"]=="remote" and b["cancel_ms"] is None
                        and b["conversation_id"]==old["conversation_id"] and old["expires_ms"]>now):
                    self.db.execute("UPDATE decisions SET route='CALLBACK' WHERE decision_id=?",
                                    (old["decision_id"],))
                    return "WAITING_USER"
            if not old or old["state"]=="CONSUMED":
                return "UNCERTAIN"
        if old and old["state"] in (*OPEN,"DELIVERING"):
            self.stop(old["decision_id"],"UNCERTAIN")
            return "UNCERTAIN"
        return outcome.state

    def deadline(self):
        return self.db.execute("""SELECT min(CASE WHEN t.mode='away' THEN
               min(d.expires_ms,coalesce(s.away_until_ms,0)) ELSE d.expires_ms END)
           FROM decisions d JOIN tasks t USING(task_id) JOIN sources s USING(account_id,chat_id)
           WHERE t.account_id=? AND t.chat_id=? AND (d.state IN ('PENDING','ANSWERED')
             OR EXISTS (SELECT 1 FROM turns x WHERE x.callback_id=d.decision_id AND x.state='QUEUED'))""",
           self.store.key).fetchone()[0]

    def expire(self, now):
        rows = self.db.execute("""SELECT d.* FROM decisions d JOIN tasks t USING(task_id)
            JOIN sources s USING(account_id,chat_id) WHERE t.account_id=? AND t.chat_id=?
            AND (d.expires_ms<=? OR (t.mode='away' AND coalesce(s.away_until_ms,0)<=?))
            AND (d.state IN ('PENDING','ANSWERED') OR EXISTS (SELECT 1 FROM turns x
                WHERE x.callback_id=d.decision_id AND x.state='QUEUED'))""", (*self.store.key,now,now)).fetchall()
        for d in rows:
            self.stop(d["decision_id"],"EXPIRED")
            if self.db.execute("""UPDATE turns SET state='CANCELLED',exited_ms=? WHERE callback_id=?
                                 AND state='QUEUED'""",(now,d["decision_id"])).rowcount:
                self.db.execute("UPDATE tasks SET state='CANCELLED',updated_ms=? WHERE task_id=?",
                                (now,d["task_id"]))
        return bool(rows)

    def enqueue_callbacks(self, now):
        if not self.db.in_transaction:
            raise RuntimeError("transaction required")
        self.expire(now)
        rows = self.db.execute("""SELECT d.* FROM decisions d JOIN tasks t USING(task_id)
            JOIN sources s USING(account_id,chat_id) JOIN turns x ON x.turn_id=d.turn_id AND x.task_id=t.task_id
            WHERE s.account_id=? AND s.chat_id=? AND s.auth_state='ONLINE' AND s.paused=0 AND s.gap_s IS NULL
            AND d.route='CALLBACK' AND d.state='ANSWERED' AND d.delivery_id IS NULL AND d.expires_ms>?
            AND t.state='WAITING_USER' AND t.mode='remote' AND t.cancel_ms IS NULL
            AND t.conversation_id=d.conversation_id AND x.conversation_id=d.conversation_id
            AND x.state='WAITING_USER' AND x.exited_ms IS NOT NULL AND x.exit_code=0 AND x.write_root=t.cwd
            AND d.version=(SELECT max(version) FROM decisions WHERE turn_id=d.turn_id)
            AND NOT EXISTS (SELECT 1 FROM turns WHERE callback_id=d.decision_id)""",
            (*self.store.key,now)).fetchall()
        for d in rows:
            if not self.posted(d) or not self.acknowledged(d):
                continue
            did, task = d["decision_id"], d["task_id"]
            if not self.db.execute("""UPDATE decisions SET state='DELIVERING',delivery_id=? WHERE
                    decision_id=? AND route='CALLBACK' AND state='ANSWERED' AND expires_ms>?""",
                    (uuid.uuid4().hex,did,now)).rowcount:
                continue
            self.db.execute("""INSERT INTO turns(turn_id,task_id,seq,input_msg,callback_id,conversation_id,state)
                SELECT ?,?,max(seq)+1,?,?,?,'QUEUED' FROM turns WHERE task_id=?""",
                (uuid.uuid4().hex,task,d["answer_msg"],did,d["conversation_id"],task))
            self.db.execute("UPDATE decisions SET state='CONSUMED', consumed_ms=? WHERE decision_id=?",(now,did))
            self.db.execute("UPDATE tasks SET state='QUEUED',updated_ms=? WHERE task_id=?", (now,task))

    def prompt(self, turn, now):
        d = self.get(turn["callback_id"])
        b = self.binding(d["turn_id"])
        if (not b or b["mode"]!="remote" or b["state"]!="WAITING_USER" or b["cancel_ms"] is not None
                or not b["exited_ms"] or b["exit_code"]!=0 or b["write_root"]!=turn["cwd"]
                or d["task_id"]!=turn["task_id"] or d["state"]!="CONSUMED" or d["route"]!="CALLBACK"
                or d["expires_ms"]<=now or d["answer_msg"]!=turn["input_msg"] or not self.acknowledged(d)
                or b["conversation_id"]!=d["conversation_id"] or d["conversation_id"]!=turn["conversation_id"]
                or self.latest(d["turn_id"])["decision_id"]!=d["decision_id"]):
            raise PermissionError("invalid continuation")
        data = business(json.loads(self.store.get(d["question_ref"])))
        if data["options"]!=json.loads(d["options_json"]) or data["multiple"]!=bool(d["multiple"]):
            raise ValueError("changed decision")
        options = {o["id"]:o for o in data["options"]}
        ids = json.loads(d["selected_json"])
        if (not ids or not isinstance(ids,list) or len(ids)!=len(set(ids))
                or len(ids)>1 and not data["multiple"] or any(options[k].get("reject") for k in ids)):
            raise ValueError("invalid selections")
        return json.dumps(dict(question=data["question"],scope=data["scope"],version=d["version"],
                               selected=[options[i] for i in ids],notice="仅对此业务选择有效"),ensure_ascii=False)
