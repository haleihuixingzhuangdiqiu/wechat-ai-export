"""Event-driven turn admission. The database, not the subprocess, owns task state."""
import asyncio
import json
import os
import sqlite3
import uuid

from .agy_runner import MODEL, Outcome
from .media import Media
from .store import millis


class Turn:
    def __init__(self, owner, row, root):
        self.owner, self.row, self.root = owner, row, root
        self.db, self.store = owner.db, owner.store
        self.task, self.id = row["task_id"], row["turn_id"]
        self.cancel = asyncio.Event()
        self.initialized_event = asyncio.Event()
        self.timer = self.worker = None
        self.reminded = False

    def cancelled(self):
        return self.cancel.is_set() or self.store.task(self.task)["cancel_ms"] is not None

    def started(self, pid, identity):
        now = millis()
        with self.store.transaction():
            if not self.db.execute("""UPDATE turns SET state='RUNNING',pid=?,pgid=?,start_identity=?,
                    started_ms=?,deadline_ms=? WHERE turn_id=? AND state='STARTING' AND owner_epoch=?""",
                    (pid,pid,identity,now,now+int(1000*self.owner.runner.timeout),self.id,self.owner.epoch)).rowcount:
                raise ValueError("lost ownership")
            if self.cancelled():
                self.cancel.set()
            else:
                self.db.execute("UPDATE tasks SET state='RUNNING',updated_ms=? WHERE task_id=?", (now,self.task))
        self.progress()
        self.owner.bridge.changed.set()

    def owns(self, pid, identity):
        return bool(self.db.execute("""SELECT 1 FROM turns WHERE turn_id=? AND task_id=? AND pid=? AND pgid=?
                AND start_identity=? AND owner_epoch=? AND state IN ('RUNNING','STOPPING')""",
                (self.id,self.task,pid,pid,identity,self.owner.epoch)).fetchone())

    def initialized(self, cid):
        try:
            with self.store.transaction():
                if not self.db.execute("""UPDATE tasks SET conversation_id=? WHERE task_id=?
                        AND (conversation_id IS NULL OR conversation_id=?)""", (cid,self.task,cid)).rowcount:
                    raise ValueError("session changed")
                self.db.execute("UPDATE turns SET conversation_id=? WHERE turn_id=?", (cid,self.id))
        except sqlite3.IntegrityError as exc:
            raise ValueError("session already bound") from exc
        self.initialized_event.set()
        self.progress()
        self.owner.bridge.changed.set()

    def progress(self):
        if self.timer:
            self.timer.cancel()
        if not self.reminded and not self.cancelled():
            self.timer = asyncio.get_running_loop().call_later(self.owner.stall, self.remind)

    def remind(self):
        if self.reminded or self.cancelled():
            return
        self.reminded = True
        with self.store.transaction():
            self.store.outbox.queue("stall/"+self.id, "暂时没有新进度，任务仍在运行。", millis(),
                                    "CONTROL", self.task, self.id)
        self.owner.notify()

    def stopping(self):
        if self.timer:
            self.timer.cancel()
        with self.store.transaction():
            self.db.execute("UPDATE turns SET state='STOPPING' WHERE turn_id=? AND state='RUNNING'", (self.id,))
            self.db.execute("UPDATE tasks SET state='STOPPING' WHERE task_id=?", (self.task,))

    async def execute(self):
        import shutil, tempfile
        voice = self.row["msg_type"] == 34
        image = self.row["msg_type"] == 3
        outcome, prepared, extra_dirs, img_dir = Outcome("UNCERTAIN"), None, (), None
        try:
            if self.row["callback_id"]:
                try:
                    prompt = self.store.decisions.prompt(self.row,millis())
                except PermissionError:
                    self.finish(Outcome("CANCELLED"))
                    return
            elif voice:
                try:
                    prompt = await self.owner.media.voice(self.owner.bridge, self.row)
                except Exception:
                    self.finish(Outcome("CANCELLED" if self.cancelled() else "FAILED"),
                                message="语音识别未完成，请改发文字。")
                    return
            elif image:
                try:
                    img_dir = tempfile.mkdtemp(dir=self.owner.media.inbound, prefix="img-")
                    os.chmod(img_dir, 0o700)
                    img_path = await self.owner.media.image(self.owner.bridge, self.row, img_dir)
                    extra_dirs = (img_dir,)
                    prompt = (
                        f"用户通过微信发来一张图片（本地路径：{img_path}）。"
                        "请使用 read_file 查看图片并用简体中文简洁说明或解答图片中的关键内容。"
                        "如需用户进一步说明意图，简洁回复即可（系统将自动开放 60 秒免编号追问窗口）。"
                    )
                except Exception:
                    self.finish(Outcome("CANCELLED" if self.cancelled() else "FAILED"),
                                message="图片读取失败，请重新发送或改发文字。")
                    return
            else:
                prompt = self.store.get(self.row["body_ref"]).decode()
            if self.cancelled():
                outcome = Outcome("CANCELLED")
            elif not self.owner.ready() or self.store.source()["epoch"] != self.row["epoch"]:
                outcome = Outcome("FAILED")
            else:
                run_kw = {"extra_dirs": extra_dirs} if extra_dirs else {}
                outcome = await self.owner.runner.run(self.root, self.row["conversation_id"], prompt,
                                                      self.cancel, self, **run_kw)
            if self.timer:
                self.timer.cancel()
            if outcome.state == "SUCCEEDED":
                try:
                    prepared = await asyncio.to_thread(self.owner.media.prepare, self.id, outcome.output,
                                                       self.owner.bridge.client.service)
                except Exception:
                    # Execution finished. An unsafe artifact must not cause a second execution.
                    prepared = (outcome.output["text"]+"\n附件未通过校验，未投递。", [])
        except Exception:
            outcome = Outcome("UNCERTAIN")
        finally:
            if self.timer:
                self.timer.cancel()
            if img_dir:
                shutil.rmtree(img_dir, ignore_errors=True)
        self.finish(outcome, prepared)

    def finish(self, outcome, prepared=None, message=None):
        state, now = outcome.state, millis()
        with self.store.transaction():
            if self.cancelled() and state != "UNCERTAIN":
                state, message = "CANCELLED", None
            if self.owner.bridge.ask:
                if state=="CANCELLED":
                    self.db.execute("""UPDATE decisions SET state='CANCELLED',route='HOLD'
                        WHERE turn_id=? AND state IN ('PENDING','ANSWERED','DELIVERING')""",(self.id,))
                else:
                    state = self.store.decisions.finish(self.id,outcome,now)
            result = None
            if state in ("SUCCEEDED","WAITING_USER"):
                result = self.store.put(json.dumps(outcome.output, ensure_ascii=False).encode())
            self.db.execute("""UPDATE turns SET state=?,exited_ms=?,exit_code=?,result_ref=?
                    WHERE turn_id=? AND owner_epoch=?""",
                    (state,now if outcome.code is not None or state != "UNCERTAIN" else None,
                     outcome.code,result,self.id,self.owner.epoch))
            task_state = state
            if state == "SUCCEEDED":
                next_turn = self.db.execute("""SELECT state FROM turns WHERE task_id=? AND
                    state IN ('QUEUED','ACK_PENDING') ORDER BY seq LIMIT 1""", (self.task,)).fetchone()
                if next_turn:
                    task_state = next_turn[0]
            self.db.execute("UPDATE tasks SET state=?,updated_ms=? WHERE task_id=?", (task_state,now,self.task))
            self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE logical_key=? AND state='PENDING'",
                            ("stall/"+self.id,))
            if state == "SUCCEEDED":
                follow = ((outcome.output["followup"] or self.row["msg_type"] == 3)
                          and task_state == state and not self.store.source()["paused"])
                self.owner.media.enqueue(self.task,self.id,now,follow,prepared)
            elif state == "WAITING_DESKTOP":
                self.store.modes.gate(self.task,self.id,now)
            elif state != "WAITING_USER":
                key, kind = "result/"+self.id, "RESULT"
                message = message or {
                    "FAILED": "执行失败，请核查任务。",
                    "TIMED_OUT": "执行超时，进程组已退出。",
                    "CANCELLED": "任务已取消。",
                    "UNCERTAIN": "执行状态未确认，已停止自动续跑，请回电脑核查。",
                }[state]
                self.store.outbox.queue(key, message, now, kind, self.task, self.id)
        self.owner.notify()


class Scheduler:
    def __init__(self, bridge, runner, media=None, *, limit=2, stall=300):
        if limit < 1 or stall <= 0:
            raise ValueError("invalid scheduler limits")
        self.bridge, self.runner = bridge, runner
        self.store, self.db = bridge.store, bridge.store.db
        self.limit, self.stall = limit, stall
        self.media = media or Media(self.store)
        self.epoch = uuid.uuid4().hex
        self.active = {}
        self.wake = asyncio.Event()
        self.closed = False
        self.error = None

    def notify(self):
        self.bridge.changed.set()
        self.bridge.writable.set()
        self.bridge.schedule_cleanup()
        self.bridge.dispatch()

    def ready(self):
        src = self.store.source()
        return (not self.closed and not self.bridge.stop.is_set() and self.bridge.allowed
                and not src["paused"] and src["auth_state"] == "ONLINE" and src["gap_s"] is None
                and self.bridge.authorized(self.bridge.revision)
                and self.bridge.client.service.epoch == src["epoch"])

    def claim(self):
        with self.store.transaction():
            if not self.ready():
                return
            if self.bridge.ask:
                self.store.decisions.enqueue_callbacks(millis())
            rows = self.db.execute("""SELECT x.*,t.model,t.cwd,t.workspace,i.body_ref,i.local_id,i.svr_id,
                      i.create_s,i.msg_type,s.epoch FROM turns x JOIN tasks t USING(task_id)
                    JOIN sources s USING(account_id,chat_id)
                    JOIN inbox i ON i.msg_id=x.input_msg AND i.account_id=t.account_id AND i.chat_id=t.chat_id
                    JOIN outbox a ON ((a.turn_id=x.turn_id AND x.callback_id IS NULL)
                      OR (a.decision_id=x.callback_id AND a.turn_id IS NULL))
                      AND a.task_id=t.task_id AND a.cause_msg=i.msg_id
                      AND a.account_id=t.account_id AND a.chat_id=t.chat_id
                    WHERE t.account_id=? AND t.chat_id=? AND x.state='QUEUED' AND t.state='QUEUED'
                      AND i.disposition='INPUT' AND (i.is_self=1 OR i.chat_id=i.account_id) AND i.sender_id=t.account_id
                      AND t.cancel_ms IS NULL AND a.kind='ACK' AND a.state IN ('ACCEPTED','RECONCILED')
                      AND x.conversation_id IS t.conversation_id
                      AND (x.seq=1 OR x.conversation_id IS NOT NULL)
                      -- Defer queued text until this task's approved continuation has finished.
                      AND (x.callback_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM turns c
                           WHERE c.task_id=t.task_id AND c.callback_id IS NOT NULL AND c.state='QUEUED'))
                      AND NOT EXISTS (SELECT 1 FROM turns y WHERE y.task_id=t.task_id AND y.seq<x.seq
                                      AND y.state NOT IN ('SUCCEEDED','CANCELLED')
                                      AND NOT (x.callback_id IS NOT NULL AND y.state IN ('ACK_PENDING','QUEUED'))
                                      AND NOT (y.state='WAITING_USER' AND EXISTS (
                                          SELECT 1 FROM decisions d WHERE d.turn_id=y.turn_id
                                          AND d.route='CALLBACK' AND d.state='CONSUMED')))
                    ORDER BY a.accepted_ms,a.rowid""", self.store.key).fetchall()
            for row in rows:
                try:
                    root = self.runner.root(row["cwd"])
                    if self.runner.root(row["workspace"]) != root or row["model"] != MODEL:
                        raise ValueError("unexpected workspace or model")
                except (OSError, ValueError, RuntimeError):
                    self.db.execute("UPDATE turns SET state='FAILED',exited_ms=? WHERE turn_id=?",
                                    (millis(),row["turn_id"]))
                    self.db.execute("UPDATE tasks SET state='FAILED' WHERE task_id=?", (row["task_id"],))
                    continue
                if self.db.execute("""SELECT 1 FROM turns WHERE state IN ('STARTING','RUNNING','STOPPING','UNCERTAIN')
                        AND (task_id=? OR conversation_id=? OR write_root=?)""",
                        (row["task_id"],row["conversation_id"],root)).fetchone():
                    continue
                self.db.execute("""UPDATE turns SET state='STARTING',owner_epoch=?,write_root=?
                                WHERE turn_id=?""", (self.epoch,root,row["turn_id"]))
                self.db.execute("UPDATE tasks SET state='STARTING',cwd=? WHERE task_id=?", (root,row["task_id"]))
                return Turn(self,row,root)

    def done(self, turn, worker):
        self.active.pop(turn.id, None)
        for key in list(self.media.grants):
            if key[0] == turn.id:
                del self.media.grants[key]
        if not worker.cancelled() and worker.exception():
            self.error = worker.exception()
            self.bridge.stop.set()
        self.wake.set()

    async def run(self):
        while not self.closed:
            await self.wake.wait()
            self.wake.clear()
            for turn in self.active.values():
                if turn.cancelled():
                    turn.cancel.set()
            while len(self.active) < self.limit:
                try:
                    turn = self.claim()
                except (OSError, ValueError) as exc:
                    self.bridge.fault(exc)
                    break
                if not turn:
                    break
                self.active[turn.id] = turn
                turn.worker = asyncio.create_task(turn.execute())
                turn.worker.add_done_callback(lambda w, t=turn: self.done(t,w))

    async def close(self):
        self.closed = True
        self.wake.set()
        for turn in self.active.values():
            turn.cancel.set()
        await asyncio.gather(*(turn.worker for turn in self.active.values()), return_exceptions=True)
        if self.error:
            raise self.error
