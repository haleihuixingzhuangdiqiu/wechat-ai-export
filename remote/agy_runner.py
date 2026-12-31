"""One isolated CLI process per turn. Callbacks execute on the SQLite owner loop."""
import asyncio
import codecs
import ctypes
import json
import math
import os
import re
import signal
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .protocol import CODE
from .wechat_client import decode

AGY = Path.home()/".local/bin/agy"
MODEL = "gemini-pro-orchestrator-neon"
SETTINGS = '{"agentMode":"","toolPermission":"request-review"}'
MAX_LINE = 1024 * 1024
GATE = re.compile(
    r"permission[ _-]?(?:request(?:ed)?|required|denied|prompt)|request_permission|"
    r"soft[ _-]denied|permissions\.allow|(?:denied|blocked) (?:tool|action)|"
    r"\btool\b.{0,80}\b(?:denied|blocked)\b|(?:needs?|requires?) approval|"
    r"(?:requires?|needs?|awaiting|waiting for) (?:user |your |manual |explicit |desktop )?"
    r"(?:approval|confirmation|permission|authorization)|not authorized|operation not permitted|"
    r"access denied|approval[ _-](?:required|pending)|security prompt|sandbox denied|"
    r"(?:需要|请求|等待|请在桌面|未获).{0,24}(?:授权|审批|确认权限)|权限被拒绝|拒绝访问", re.I)
TOOL_ERROR = re.compile(r"tool[ _-](?:execution[ _-])?(?:error|failed|failure)|工具执行失败", re.I)
SECRET = re.compile(r"(?i)(?:bearer\s+\S+|(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+|"
                    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9_-]{16,})")


@dataclass(frozen=True)
class Outcome:
    state: str
    code: Optional[int] = None
    output: Optional[dict] = None


def session(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("full session id required")
    return value


def _text(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or "\0" in value or SECRET.search(value)):
        raise ValueError("unsafe response")
    value.encode()
    return value


def parse_output(value):
    text = _text(value, MAX_LINE).strip()
    if not text.startswith("{"):
        return dict(kind="result", text=text, artifacts=[], followup=False)
    obj = decode(text.encode())
    kind = obj.get("kind")
    if kind == "result":
        if (set(obj) - {"kind", "text", "artifacts", "followup"}
                or type(obj.setdefault("followup", False)) is not bool):
            raise ValueError("result fields")
        _text(obj["text"], MAX_LINE)
        items = obj.setdefault("artifacts", [])
        if not isinstance(items, list) or len(items) > 8:
            raise ValueError("artifact count")
        seen = set()
        for item in items:
            if (not isinstance(item, dict) or set(item) != {"id", "kind"}
                    or item["kind"] not in ("image", "file", "video", "voice")
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["id"]) or item["id"] in seen):
                raise ValueError("artifact contract")
            seen.add(item["id"])
    elif kind == "needs_input":
        if set(obj) != {"kind", "question", "scope", "options", "multiple"} or type(obj["multiple"]) is not bool:
            raise ValueError("question fields")
        _text(obj["question"], 500)
        _text(obj["scope"], 300)
        options = obj["options"]
        if not isinstance(options, list) or not 2 <= len(options) <= 8:
            raise ValueError("options")
        ids = set()
        for option in options:
            if (not isinstance(option, dict) or set(option) - {"id", "label", "reject"}
                    or type(option.get("reject", False)) is not bool
                    or not re.fullmatch("[0-9]{1,12}", option["id"]) or option["id"] in ids):
                raise ValueError("option")
            ids.add(option["id"])
            _text(option["label"], 80)
    elif kind == "handoff":
        if (set(obj) != {"kind", "decision_id", "version"}
                or not re.fullmatch("A"+CODE, obj["decision_id"])
                or type(obj["version"]) is not int or obj["version"] < 1):
            raise ValueError("handoff")
    else:
        raise ValueError("unknown structured result")
    return obj


def process_identity(pid):
    # Darwin rusage_info_v0. The absolute start time survives exec, unlike argv.
    usage = (ctypes.c_uint64 * 12)()
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    if (lib.proc_pid_rusage(pid, 0, ctypes.byref(usage)) or not usage[10]
            or os.getpgid(pid) != pid or os.getsid(pid) != pid or pid <= 1):
        raise ProcessLookupError("unverified process group")
    return str(usage[10])


def group_gone(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


class Stream:
    def __init__(self, cwd, conversation, hooks):
        self.cwd, self.expected, self.hooks = cwd, conversation, hooks
        self.cid = self.result = None
        self.bad = self.tool_error = False
        self.gate = asyncio.Event()
        self.invalid = asyncio.Event()
        self.tail = ""
        self.decoder = codecs.getincrementaldecoder("utf8")("replace")
        self.buf = bytearray()
        self.discard = False

    def inspect(self, text):
        if GATE.search(text):
            self.gate.set()
        if TOOL_ERROR.search(text):
            self.tool_error = True

    def stderr(self, data):
        combined = self.tail + self.decoder.decode(data, final=not data)
        self.inspect(combined)
        self.tail = combined[-128:]

    def stdout(self, data):
        for piece in data.splitlines(keepends=True) if data else [b""]:
            if len(self.buf)+len(piece) > MAX_LINE:
                self.discard = self.bad = True
                self.invalid.set()
                self.buf.clear()
            if not self.discard:
                self.buf.extend(piece)
            if not data or piece.endswith(b"\n"):
                if self.buf.strip():
                    try:
                        self.frame(decode(bytes(self.buf)))
                    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                        self.bad = True
                        self.invalid.set()
                self.buf.clear()
                self.discard = False

    def frame(self, obj):
        event = obj["event"]
        if self.result is not None:
            raise ValueError("event after terminal")
        if event == "init":
            init = obj["init"]
            cid = session(obj["conversation_id"])
            if (self.cid or self.expected not in (None, cid) or init.get("conversation_id", cid) != cid
                    or init.get("model") != MODEL or init.get("permission_mode") != "request-review"
                    or init.get("cwd", obj.get("cwd")) != self.cwd or obj.get("cwd", self.cwd) != self.cwd):
                raise ValueError("unexpected init")
            self.hooks.initialized(cid)
            self.cid = cid
        elif event == "step_update":
            if not self.cid:
                raise ValueError("early update")
            step = obj["step_update"]
            if step.get("step_type") != "user_input":
                for key in ("text_delta", "error", "message", "tool_error", "tool_result"):
                    if step.get(key):
                        self.inspect(str(step[key]))
            if step.get("tool_name") == "ask_permission" or step.get("permission_request"):
                self.gate.set()
            if (step.get("error") or step.get("is_error") or step.get("tool_error")
                    or step.get("state",step.get("status")) in ("ERROR", "FAILED", "FAILURE")):
                self.tool_error = True
            if (obj.get("conversation_id", self.cid) == self.cid
                    and step.get("conversation_id") == self.cid):
                self.hooks.progress()
        elif event == "result":
            result = obj["result"]
            if (not self.cid or obj.get("conversation_id", self.cid) != self.cid
                    or result.get("conversation_id") != self.cid or not isinstance(result.get("status"), str)
                    or not isinstance(result.get("response"), str)):
                raise ValueError("unexpected result")
            if result.get("error") or result.get("tool_errors") or result.get("tool_error"):
                self.inspect(str(result.get("error", "")))
                self.tool_error = True
            self.inspect(result["response"])
            self.result = result
        elif event in ("permission_request", "approval_required"):
            self.gate.set()
        elif event in ("error", "tool_error"):
            self.inspect(json.dumps(obj, ensure_ascii=False))
            self.tool_error = True
        else:
            raise ValueError("unknown event")

    def outcome(self, rc):
        if self.bad or self.result is None or self.cid is None:
            return Outcome("UNCERTAIN", rc)
        if self.result["status"] in ("ERROR","FAILED","FAILURE"):
            return Outcome("FAILED", rc)
        if rc or self.tool_error or self.result["status"] != "SUCCESS":
            return Outcome("UNCERTAIN", rc)
        try:
            output = parse_output(self.result["response"])
        except (ValueError, TypeError, KeyError, RecursionError):
            return Outcome("UNCERTAIN", rc)
        return Outcome("SUCCEEDED" if output["kind"] == "result" else "WAITING_USER", rc, output)


async def drain(pipe, consume):
    """Bound each read, including a stderr stream with no line breaks."""
    loop = asyncio.get_running_loop()
    eof = loop.create_future()
    fd = pipe.fileno()

    def read():
        try:
            data = os.read(fd, 32768)
            consume(data)
            if not data:
                loop.remove_reader(fd)
                eof.set_result(None)
        except Exception as exc:
            loop.remove_reader(fd)
            eof.set_exception(exc)

    loop.add_reader(fd, read)
    try:
        await eof
    finally:
        loop.remove_reader(fd)
        pipe.close()


async def feed(pipe, payload):
    loop = asyncio.get_running_loop()
    fd = pipe.fileno()
    try:
        os.set_blocking(fd, False)
        view = memoryview(payload)
        while view:
            try:
                view = view[os.write(fd, view):]
            except BlockingIOError:
                ready = loop.create_future()
                def notify():
                    loop.remove_writer(fd)
                    ready.set_result(None)
                loop.add_writer(fd, notify)
                await ready
    finally:
        loop.remove_writer(fd)
        pipe.close()

def reap(proc):
    # A process of uncertain ownership must not block event-loop shutdown.
    loop = asyncio.get_running_loop()
    exited = loop.create_future()

    def wait():
        rc = proc.wait()
        try:
            loop.call_soon_threadsafe(exited.set_result, rc)
        except RuntimeError:
            pass  # loop already closed after an unconfirmed stop

    threading.Thread(target=wait, daemon=True).start()
    return exited


class Runner:
    def __init__(self, worktrees, *, timeout=1800, grace=5, fake=False):
        self.roots = {}
        for root in worktrees:
            path = Path(root).resolve(strict=True)
            info = path.stat()
            self.roots[path] = (info.st_dev,info.st_ino)
        if not self.roots or not 0 < timeout <= 86400 or not 0 < grace <= 60:
            raise ValueError("invalid execution limits")
        self.timeout, self.grace, self.fake = timeout, grace, fake

    def root(self, cwd):
        path = Path(cwd)
        canonical = path.resolve(strict=True)
        info = canonical.stat()
        if (not path.is_absolute() or not canonical.is_dir()
                or self.roots.get(canonical) != (info.st_dev,info.st_ino)):
            raise ValueError("unapproved worktree")
        return str(canonical)

    def argv(self, cid, extra_dirs=()):
        if self.fake:
            if os.environ.get("WXREMOTE_TEST_ONLY") != "1":
                raise ValueError("fixture mode required")
            script = Path(__file__).resolve().parents[1]/"tests/remote/fake_agy.py"
            cmd = ["/usr/bin/python3", "-B", str(script)]
        else:
            if os.environ.get("WXREMOTE_TEST_ONLY"):
                raise ValueError("live CLI disabled")
            cmd = [str(AGY)]
        duration = "30m" if self.timeout == 1800 else f"{math.ceil(self.timeout)}s"
        cmd += ["--model", MODEL, "--sandbox", "--settings", SETTINGS,
                "--input-format", "stream-json", "--output-format", "stream-json",
                "--print-timeout", duration, "--disable-slash-commands"]
        for d in extra_dirs:
            cmd += ["--add-dir", str(d)]
        return cmd + (["--conversation", session(cid)] if cid is not None else [])

    async def stop(self, pid, identity, exited, hooks):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            if exited.done():
                break
            try:
                if not identity or process_identity(pid) != identity or not hooks.owns(pid, identity):
                    return False
                os.killpg(pid, sig)
            except OSError:
                # Darwin may refuse the lookup/signal while the group leader
                # is exiting. Never escalate after a failed check. Only the
                # original wait() plus a vanished group can confirm shutdown.
                if not identity or not hooks.owns(pid, identity):
                    return False
                break
            done, _ = await asyncio.wait({exited}, timeout=self.grace if sig != signal.SIGKILL else 2)
            if done:
                break
        if not exited.done():
            await asyncio.wait({exited}, timeout=1)
        return exited.done() and group_gone(pid)

    async def run(self, cwd, conversation, prompt, cancel, hooks, *, fixture_fd=None, extra_dirs=()):
        cwd = self.root(cwd)
        argv = self.argv(conversation, extra_dirs=extra_dirs)
        payload = json.dumps({"event": "user", "message": {"content": prompt}},
                             ensure_ascii=False).encode()+b"\n"
        if not prompt.strip() or len(payload) > MAX_LINE:
            return Outcome("FAILED")
        if cancel.is_set() or hooks.cancelled():
            return Outcome("CANCELLED")
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
               "HOME": cwd if self.fake else str(Path.home())}
        inherited = ()
        if fixture_fd is not None:
            if not self.fake:
                raise PermissionError("fixture channel forbidden")
            inherited = (fixture_fd,)
            env["WX_ASK_FD"] = str(fixture_fd)
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                    start_new_session=True, close_fds=True, pass_fds=inherited)
        except OSError:
            return Outcome("FAILED")
        stream = Stream(cwd, conversation, hooks)
        pid = proc.pid
        identity = None
        try:
            identity = process_identity(pid)
            hooks.started(pid, identity)
        except Exception:
            stream.bad = True
        if hooks.cancelled() or stream.bad:
            cancel.set()
        # Do not give a task to a process whose ownership could not be recorded.
        ios = [asyncio.create_task(drain(proc.stdout, stream.stdout)),
               asyncio.create_task(drain(proc.stderr, stream.stderr)),
               asyncio.create_task(feed(proc.stdin, b"" if cancel.is_set() else payload))]
        exited = reap(proc)
        cancelled = asyncio.create_task(cancel.wait())
        gate = asyncio.create_task(stream.gate.wait())
        invalid = asyncio.create_task(stream.invalid.wait())
        state = None
        try:
            done, _ = await asyncio.wait({exited, cancelled, gate, invalid}, timeout=self.timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not identity or invalid in done:
                state = "UNCERTAIN"
            elif cancelled in done or hooks.cancelled():
                state = "CANCELLED"
            elif gate in done:
                state = "WAITING_DESKTOP"
            elif not done:
                state = "TIMED_OUT"
            if state:
                hooks.stopping()
                if state == "WAITING_DESKTOP" and stream.result is not None and not exited.done():
                    # A terminal soft refusal can arrive just before wait().
                    # Avoid interrupting normal teardown, without waiting on
                    # an interactive permission request that has no result.
                    await asyncio.wait({exited}, timeout=min(.1, self.grace))
                if not await self.stop(pid, identity, exited, hooks):
                    return Outcome("UNCERTAIN")
            _, pending = await asyncio.wait(ios, timeout=1)
            if pending or not group_gone(pid) or not identity:
                return Outcome("UNCERTAIN", proc.returncode)
            if cancel.is_set() or hooks.cancelled():
                return Outcome("CANCELLED", proc.returncode)
            if stream.gate.is_set():
                return Outcome("WAITING_DESKTOP", proc.returncode)
            if state:
                return Outcome(state, proc.returncode)
            if any(t.exception() for t in ios):
                return Outcome("UNCERTAIN", proc.returncode)
            return stream.outcome(exited.result())
        finally:
            for task in [*ios, cancelled, gate, invalid]:
                task.cancel()
            await asyncio.gather(*ios, cancelled, gate, invalid, return_exceptions=True)
