"""The asyncio loop is the sole owner of the SQLite connection."""
import asyncio
import json
import os
import signal
import time
import uuid
import zipfile
from pathlib import Path

from .event_source import Batch, Watch
from .ask_server import AskServer
from .identity import Identity, OWNER, Unverified
from .outbox import digest
from .scheduler import Scheduler
from .store import Store, exclusive, holds_lock, millis
from .health import report, birth
from .wechat_client import Client, Gap, IPCError, Saturated, decode, discover, read_private, windows

FAILURES = (OSError, asyncio.TimeoutError, EOFError, IPCError, ValueError, TypeError,
            KeyError, zipfile.BadZipFile, Saturated)


async def wait_event(event, seconds):
    if seconds is None:
        await event.wait()
    elif seconds > 0:
        try:
            await asyncio.wait_for(event.wait(), seconds)
        except asyncio.TimeoutError:
            pass


class Bridge:
    def __init__(self, store, watcher, factory, policy, send_enabled=False, *,
                 runner=None, media=None, stall=300, tool_limit=None):
        self.store, self.watch, self.factory, self.policy = store, watcher, factory, policy
        self.identity, self.outbox = store.identity, store.outbox
        self.enabled = send_enabled
        self.allowed = False
        self.state, self.coverage, self.last_error = "DISCOVER", "starting", None
        self.client = self.bound = None
        self.batch = Batch()
        self.readable, self.writable, self.stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.ready, self.changed = asyncio.Event(), asyncio.Event()
        self.failures = self.revision = 0
        self.retry_at, self.inhibit_until = None, 0
        self.recover = True
        self.read_lock = asyncio.Lock()
        self.workers = []
        self.metrics = {"scans": 0, "accepted": 0, "late": 0}
        self.cleanups = set()
        self.cleanup_timer = None
        self.scheduler = Scheduler(self, runner, media, stall=stall) if runner else None
        self.ask, self.tool_limit = None, tool_limit
        self.host, self.launch_id = None, uuid.uuid4().hex
        self.standby, self.access = False, "ok"
        self.review_through = 0

    async def start_approvals(self):
        self.ask = AskServer(self, self.tool_limit, allow_pair=self.scheduler.runner.fake)
        await self.ask.start()

    def dispatch(self):
        self.store.modes.schedule(self)
        if self.ask:
            self.ask.sync()
        if self.scheduler:
            self.scheduler.wake.set()

    def schedule_cleanup(self):
        if self.cleanup_timer is not None:
            return
        now = millis()
        due = self.store.next_expiry(now)
        if due is not None:
            self.cleanup_timer = asyncio.get_running_loop().call_later(
                (due-now)/1000, self.cleanup)

    def cleanup(self):
        self.cleanup_timer = None
        self.store.prune(millis())
        self.schedule_cleanup()

    def transition(self, state, reason=None):
        self.state, self.last_error = state, reason
        self.store.set_auth(state, self.client.service.epoch if state == "ONLINE" else None)
        self.changed.set()
        self.writable.set()
        self.store.decisions.signal()

    def invalidate(self, state, reason=None):
        self.revision += 1
        self.bound = None
        self.recover = True
        self.allowed = False
        self.transition(state, reason)

    def on_event(self, kind, scope, reason):
        now = time.monotonic()
        if kind == "denied":
            self.access = "permission_denied" if reason == "permission_denied" else "tcc_blocked"
            self.invalidate("TCC_BLOCKED", reason)
            self.batch.clear()
            self.retry_at = None
            self.readable.set()
            return
        if kind == "error":
            if reason == "fsevents_unavailable":
                self.coverage = "kqueue"
                if self.host:
                    self.invalidate("DEGRADED", reason)
                    self.stop.set()
                return
            self.invalidate("DEGRADED", reason)
            if reason == "watch_stopped":
                self.stop.set()
            return
        if self.state == "TCC_BLOCKED" and reason != "recheck":
            return
        if kind == "ready":
            self.coverage = reason
        if scope == "policy":
            self.reload_policy()
            return
        if scope in ("server", "all") or kind in ("ready", "wake"):
            self.invalidate("DISCOVER")
            self.retry_at, self.inhibit_until = None, 0
            if kind == "ready" or reason == "recheck":
                self.failures = 0
        elif self.retry_at is not None or now < self.inhibit_until:
            return
        self.batch.dirty(now, kind != "dirty")
        self.readable.set()

    def reload_policy(self):
        previous = self.allowed
        self.allowed = False
        if (self.enabled and not self.standby and self.state == "ONLINE"
                and (not self.host or self.coverage == "kqueue+fsevents")):
            try:
                policy = self.policy()
                if (policy.get("enabled") is True and isinstance(policy.get("allowlist"), list)
                        and self.identity.chat in policy["allowlist"]):
                    self.outbox.policy(policy.get("min_interval_seconds", 3), policy.get("max_per_minute", 10))
                    self.allowed = True
                    if self.last_error == "policy_blocked":
                        self.last_error = None
            except FAILURES:
                self.last_error = "policy_blocked"
            if not self.allowed:
                self.last_error = "policy_blocked"
        self.writable.set()
        if self.allowed != previous:
            self.dispatch()

    def fault(self, error):
        self.retry_at = None
        self.batch.clear()
        if isinstance(error, PermissionError):
            self.access = "permission_denied" if error.errno==13 else "tcc_blocked"
            self.invalidate("TCC_BLOCKED", "access_denied")
        elif isinstance(error, FileNotFoundError):
            self.access = "missing"
            self.invalidate("OFFLINE", "missing")
        elif isinstance(error, Unverified):
            self.invalidate("UNVERIFIED", "identity")
        elif isinstance(error, IPCError) and error.error == "not_logged_in":
            self.invalidate("WAIT_LOGIN")
        elif isinstance(error, IPCError) and error.error.startswith("bridge_not_ready"):
            self.invalidate("UNVERIFIED", "guards")
        else:
            self.failures += 1
            self.invalidate("DEGRADED", type(error).__name__)
            now = time.monotonic()
            if self.failures == 1:
                delay = 2.0
                if isinstance(error, IPCError):
                    if error.status in (409, 503):
                        delay = .3
                    elif error.status == 401:
                        delay = 0
                self.retry_at = now + delay
            else:
                self.inhibit_until = now + 30
        self.readable.set()

    async def probe(self, revision):
        self.transition("PROBING")
        client = await asyncio.to_thread(self.factory)
        status = await client.status()
        if revision != self.revision:
            return
        self.access = "ok"
        if status.get("logged_in") is not True:
            self.invalidate("WAIT_LOGIN")
            return
        bound = await self.identity.verify(client, status)
        if revision == self.revision:
            self.client, self.bound = client, bound
            self.transition("ONLINE")
            self.outbox.resume_acks(client.service.epoch)
            self.reload_policy()

    def authorized(self, revision):
        if revision != self.revision or self.state != "ONLINE":
            return False
        if self.bound != self.identity.directory():
            raise Unverified("directory replaced")
        return True

    async def scan(self, revision, recovery):
        if self.state != "ONLINE":
            await self.probe(revision)
        if not self.authorized(revision):
            return False, False
        client = self.client
        src = self.store.source()
        now = millis()//1000
        first = src["baseline_s"] is None
        recovery |= self.recover
        if first:
            lo = now-120
        else:
            lo = max(0, src["scan_hi_s"] - (3600 if recovery else 120))
            if now < src["scan_hi_s"]:
                raise Unverified("clock rollback")
        changed = unstable = False
        # A split initial window must remain one atomic frozen baseline.
        history = []
        async for _, end, rows in windows(client, lo, now+2):
            if not self.authorized(revision):
                return False, False
            if first:
                history.extend(rows)
                if end != now+2:
                    continue
                rows = history
            count, pending = self.store.ingest(rows, min(end, now), millis(), client.service.epoch,
                                               now if first else None, recovery, review=self.standby,
                                               review_through=self.review_through)
            changed |= count > 0 or first
            unstable |= pending
            self.writable.set()
            self.changed.set()
            self.dispatch()
        self.cleanups.update(client.cleanup_failures)
        self.metrics["scans"] += 1
        self.schedule_cleanup()
        self.recover = False
        self.failures = 0
        self.inhibit_until = 0
        self.ready.set()
        return changed, unstable

    async def read_loop(self):
        while not self.stop.is_set():
            self.readable.clear()
            due = self.retry_at if self.retry_at is not None else self.batch.deadline()
            now = time.monotonic()
            if due is None or now < due:
                await wait_event(self.readable, None if due is None else due-now)
                continue
            if self.retry_at is not None:
                self.retry_at = None
                self.batch.dirty(now, True)
            work = self.batch.begin(now)
            revision = self.revision
            try:
                async with self.read_lock:
                    changed, pending = await self.scan(revision, work[3])
                if revision == self.revision:
                    self.batch.finish(work, changed, pending)
            except Gap as gap:
                if revision == self.revision:
                    self.store.db.execute("UPDATE sources SET gap_s=? WHERE account_id=? AND chat_id=?",
                                          (gap.second, *self.identity.key))
                    self.invalidate("DEGRADED", "GAP")
                    self.batch.clear()
            except FAILURES as error:
                if revision == self.revision:
                    self.fault(error)

    async def send_loop(self):
        while not self.stop.is_set():
            self.writable.clear()
            if not self.allowed:
                await wait_event(self.writable, self.outbox.expire_acks(millis()))
                continue
            row, delay = self.outbox.next(millis())
            if row is None and delay==0:
                continue
            if delay != 0:
                await wait_event(self.writable, delay)
                continue
            revision, client = self.revision, self.client
            try:
                if not self.authorized(revision):
                    continue
                # Also close the gap between a file change and its vnode event.
                if self.host:
                    if not await self.host.refresh_policy() or not self.authorized(revision):
                        continue
                self.reload_policy()
                if not self.allowed:
                    continue
                row, delay = self.outbox.next(millis())
                if delay != 0 or row is None:
                    continue
                payload = self.store.get(row["payload_ref"])
                if row["priority"] == 3 and not self.scheduler:
                    self.store.db.execute("UPDATE outbox SET state='BLOCKED',error_code='media_pending' WHERE out_id=?",
                                          (row["out_id"],))
                    continue
                if digest(payload) != row["payload_sha"] or len(payload) != row["payload_bytes"]:
                    raise Unverified("payload integrity")
            except FAILURES as error:
                self.fault(error)
                continue
            attempt = self.outbox.claim(row, millis(), client.service.epoch)
            if not attempt:
                continue
            error = None
            try:
                if row["priority"] == 3:
                    await self.scheduler.media.deliver(self, row, payload)
                else:
                    await client.send(payload, row["marker"])
            except FAILURES as exc:
                error = exc
            if revision != self.revision:
                error = Unverified("old service")
            now = millis()
            state = self.outbox.finish(row, attempt, now, error)
            self.schedule_cleanup()
            self.changed.set()
            self.dispatch()
            if state in ("ACCEPTED", "RECONCILED") and row["kind"] == "ACK":
                self.metrics["accepted"] += 1
                self.metrics["late"] += int(now - row["created_ms"] > 1000)
            if revision != self.revision:
                continue
            if state == "UNKNOWN":
                self.batch.reconcile_once(time.monotonic())
                self.readable.set()
            elif isinstance(error, IPCError):
                if error.status == 403:
                    self.allowed = False
                    self.last_error = "policy_blocked"
                elif error.status in (401, 503):
                    self.fault(error)
                    if row["kind"] == "ACK" and attempt > 1:
                        self.retry_at = None  # further recovery requires a real event

    async def monitor(self):
        async for event in self.watch.events():
            self.on_event(*event)

    def health(self):
        src = self.store.source()
        verified = self.state=="ONLINE" and self.bound is not None and self.ready.is_set()
        return report(running=not self.stop.is_set(),lock_owned=holds_lock(self.store.root),
                      access=self.access,watcher=self.coverage,ipc=self.state,
                      identity="verified" if verified else "unverified",
                      policy="ready" if self.allowed else ("blocked" if self.enabled else "disabled"),
                      error=self.last_error,gap_s=src["gap_s"],standby=self.standby,
                      pid=os.getpid(),birth=birth(os.getpid()),launch_id=self.launch_id,
                      cleanup_pending=len(self.cleanups),**self.metrics)

    async def control(self, request):
        op = request.get("op")
        if op == "disable":
            self.enabled = self.allowed = False
            self.invalidate("OFFLINE", "disabled")
            self.stop.set()
        elif op == "doctor" and request.get("recheck") is True:
            if request.get("no_send"):
                if self.host:
                    probe,_ = await self.host.request("preflight",8)
                    snapshot = self.health()
                    snapshot.update(probe)
                    if probe["access"]!="ok" or probe["watcher"]!="kqueue+fsevents":
                        snapshot.update(ready=False,healthy=False,last_error="preflight_failed")
                    return snapshot
            else:
                self.on_event("rescan", "all", "recheck")
        elif op=="validate-cutover" and self.host and self.standby:
            if not self.authorized(self.revision) or not self.ready.is_set():
                raise Unverified("standby not verified")
            rev = self.revision
            if not await self.host.refresh_policy():
                raise Unverified("policy unavailable")
            if not self.authorized(rev):
                raise Unverified("identity changed")
            await self.client.dry_run()
            if not self.authorized(rev):
                raise Unverified("identity changed")
            return dict(verified=True,launch_id=self.launch_id)
        elif op=="await-baseline" and self.host:
            await asyncio.wait_for(self.ready.wait(),45)
            return dict(baseline=self.store.source()["baseline_s"] is not None)
        elif op == "reconcile":
            lo, hi = request["since"], request["until"]
            if (not request.get("review_only") is True or type(lo) is not int or type(hi) is not int
                    or not 0 < lo <= hi <= int(time.time()) or hi-lo > 86400):
                raise ValueError("invalid review window")
            rev = self.revision
            if not self.authorized(rev):
                raise Unverified("offline")
            total = unseen = held = 0
            async with self.read_lock:
                async for _, _, rows in windows(self.client, lo, hi):
                    if not self.authorized(rev):
                        raise Unverified("source changed")
                    for m in rows:
                        total += 1
                        item = self.store.db.execute(
                            "SELECT disposition FROM inbox WHERE account_id=? AND chat_id=? AND svr_id=?",
                            (*self.identity.key, m["svr_id"])).fetchone()
                        unseen += item is None
                        held += bool(item and item[0] in ("BASELINE","QUARANTINE"))
            return dict(total=total, unseen=unseen, held=held, review_only=True)
        elif op not in ("doctor", "health"):
            raise ValueError("unknown operation")
        return self.health()

    async def handle_control(self, reader, writer):
        try:
            try:
                req = decode(await asyncio.wait_for(reader.readline(), 2))
                response = await self.control(req)
            except FAILURES + (Gap,):
                response = {"error": "control_request_failed"}
            writer.write(json.dumps(response).encode()+b"\n")
            await writer.drain()
        finally:
            writer.close()

    async def run(self):
        self.store.modes.schedule(self)
        if self.scheduler:
            await self.start_approvals()
        self.workers = [asyncio.create_task(f()) for f in (self.monitor, self.read_loop, self.send_loop)]
        if self.scheduler:
            self.workers.append(asyncio.create_task(self.scheduler.run()))
        for worker in self.workers:
            worker.add_done_callback(lambda task: self.stop.set() if not task.cancelled()
                                     and task.exception() else None)
        try:
            await self.stop.wait()
        finally:
            for worker in self.workers:
                worker.cancel()
            results = await asyncio.gather(*self.workers, return_exceptions=True)
            if self.ask:
                await self.ask.close()
            if self.scheduler:
                await self.scheduler.close()
            if self.cleanup_timer:
                self.cleanup_timer.cancel()
            self.store.modes.close()
            await self.watch.close()
            for result in results:
                if isinstance(result, Exception):
                    raise result


def paths(config):
    return [Path(config[k]).expanduser() for k in ("message_dir", "service_dir", "runtime_dir")]


async def serve(config, watcher):
    messages, service_dir, root = paths(config)
    if not config.get("channels") or len(config["channels"]) != 1:
        raise Unverified("one explicitly bound source required")
    owner = config.get("account_id") or config["channels"][0]
    if config["channels"][0] not in (owner, "filehelper"):
        raise Unverified("one explicitly bound source required")
    if config["send_enabled"] is not False or os.environ.get("WXREMOTE_TEST_ONLY"):
        raise Unverified("P1 CLI is read-only. Use the isolated harness for sends.")
    identity = Identity(messages, config["anchor_svr"], config["anchor_time"], config["channels"][0],
                        account=owner, account_dir=config.get("account_dir"),
                        supervised_v1=(config.get("supervised_v1") is True))
    def factory():
        return Client(discover(service_dir, config["wechat_version"]), identity)
    with exclusive(root):
        store = Store(root, identity, Path.cwd())
        watch = Watch(watcher, messages, service_dir)
        bridge = Bridge(store, watch, factory, lambda: read_private(service_dir/"send_allowlist.json"))
        sock = root/"control.sock"
        try:
            if sock.is_socket():
                sock.unlink()
            server = await asyncio.start_unix_server(bridge.handle_control, path=str(sock), limit=4096)
            sock.chmod(0o600)
            for sig in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(sig, bridge.stop.set)
            async with server:
                await bridge.run()
        finally:
            if sock.is_socket():
                sock.unlink()
            store.close()
