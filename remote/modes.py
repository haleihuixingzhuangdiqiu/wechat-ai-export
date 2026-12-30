"""Desktop routing is opt-in per registered session and per away interval."""
import asyncio
import json

from .agy_runner import session

GATE = "需要你回电脑确认安全授权，任务已暂停。"


class Modes:
    def __init__(self, store):
        self.store = store
        self.authorized = set()
        self.timer = None

    def register(self, cid, *, approved):
        # Called by a trusted desktop adapter, never by a hook or WeChat payload.
        cid = session(cid)
        if approved is True:
            self.authorized.add(cid)
        else:
            self.authorized.discard(cid)

    def set_away(self, now, seconds=7200):
        if type(seconds) is not int or not 0 <= seconds <= 86400:
            raise ValueError("invalid away duration")
        expires = now+seconds*1000 if seconds else None
        scope = json.dumps(sorted(self.authorized)) if expires else None
        self.store.db.execute("UPDATE sources SET away_until_ms=?,away_scope=? WHERE account_id=? AND chat_id=?",
                              (expires,scope,*self.store.key))
        if expires:
            for cid in self.authorized:
                self.store.db.execute("""UPDATE tasks SET mode='away' WHERE mode='desktop' AND conversation_id=?
                    AND account_id=? AND chat_id=?""",(cid,*self.store.key))
        else:
            self.store.db.execute("""UPDATE decisions SET state='EXPIRED',route='HOLD'
                WHERE state IN ('PENDING','ANSWERED','DELIVERING') AND task_id IN
                (SELECT task_id FROM tasks WHERE mode='away' AND account_id=? AND chat_id=?)""",self.store.key)
            self.store.db.execute("UPDATE tasks SET mode='desktop' WHERE mode='away' AND account_id=? AND chat_id=?",
                                  self.store.key)

    def mode(self, origin, cid, now):
        if origin=="remote":
            return "remote"
        src = self.store.source()
        if (origin in ("away","desktop") and cid in self.authorized and
                (src["away_until_ms"] or 0)>now and cid in json.loads(src["away_scope"] or "[]")):
            return "away"
        return "desktop"

    def permitted(self, task, kind, now):
        if not task:
            return True
        row = self.store.task(task)
        mode = self.mode(row["mode"],row["conversation_id"],now)
        return mode=="remote" or mode=="away" and kind in ("ACK","DECISION","GATE")

    def schedule(self, bridge):
        from .store import millis
        self.close()
        expires = self.store.source()["away_until_ms"]
        if expires:
            self.timer = asyncio.get_running_loop().call_later(max(0,(expires-millis())/1000),
                                                               self.expire,bridge)

    def expire(self, bridge):
        from .store import millis
        now = millis()
        if 0 < (self.store.source()["away_until_ms"] or 0) <= now:
            with self.store.transaction():
                self.set_away(now,0)
            bridge.writable.set()
            bridge.changed.set()
        bridge.dispatch()

    def close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def gate(self, task, turn, now):
        key = "gate/"+turn+"/desktop"
        if (self.permitted(task,"GATE",now) and
                not self.store.db.execute("SELECT 1 FROM outbox WHERE logical_key=?",(key,)).fetchone()):
            return self.store.outbox.queue(key,GATE,now,"GATE",task,turn)
