"""One-shot batching and supervision. No periodic read or helper heartbeat."""
import asyncio
import math

from .wechat_client import decode


class Batch:
    def __init__(self):
        self.first = self.last = self.tail = None
        self.generation = 0
        self.empty = 0
        self.last_read = -math.inf
        self.recovery = False

    def dirty(self, now, recovery=False):
        self.generation += 1
        self.recovery |= recovery
        if self.first is None:
            self.first = now
        self.last = now
        self.tail = None

    def deadline(self):
        if self.first is None:
            return self.tail
        due = min(self.first + .050, self.last + .035)
        return max(due, self.last_read + .5) if self.empty >= 2 else due

    def begin(self, now):
        work = self.generation, self.last, self.first is None, self.recovery
        self.last_read = now
        self.first = self.tail = None
        self.recovery = False
        return work

    def finish(self, work, changed, unstable=False):
        generation, last, is_tail, _ = work
        self.empty = 0 if changed else self.empty + 1
        if not is_tail and generation == self.generation and (not changed or unstable):
            self.tail = last + .2

    def clear(self):
        self.first = self.tail = None

    def reconcile_once(self, now):
        # Reuse an already scheduled read, otherwise request exactly one
        # tail pass. An ambiguous POST must never create its own read loop.
        if self.first is None and self.tail is None:
            self.tail = now + .2


class Frames:
    def __init__(self):
        self.epoch = None
        self.seq = 0

    def feed(self, line):
        try:
            if len(line) > 4096 or not line.endswith(b"\n"):
                raise ValueError()
            data = decode(line)
            kind, scope = data["kind"], data["scope"]
            seq, epoch, reason = data["seq"], data["epoch"], data["reason"]
            if (data["v"] != 1 or type(seq) is not int or seq <= 0
                    or not isinstance(epoch, str) or not epoch or not isinstance(reason, str)
                    or kind not in ("ready", "dirty", "rescan", "wake", "denied", "error")
                    or scope not in ("all", "message", "server", "policy")):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            return "rescan", "all", "bad_frame"
        lost = self.seq + 1 != seq or self.epoch not in (None, epoch)
        self.seq, self.epoch = seq, epoch
        if lost and kind not in ("denied", "error"):
            return "rescan", "all", "broken_sequence"
        return kind, scope, reason


class Watch:
    def __init__(self, binary, message_dir, service_dir):
        self.argv = [str(binary), str(message_dir), str(service_dir)]
        self.process = None
        self.restarts = 0

    async def events(self):
        for attempt in range(2):
            self.restarts = attempt
            frames = Frames()
            try:
                self.process = await asyncio.create_subprocess_exec(
                    *self.argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=4096)
                while True:
                    line = await self.process.stdout.readline()
                    if not line:
                        break
                    event = frames.feed(line)
                    yield event
                    if event[0] == "denied":
                        return
            except (OSError, ValueError):
                yield "rescan", "all", "pipe_error"
            finally:
                await self.close()
            if not attempt:
                yield "rescan", "all", "eof"
        yield "error", "all", "watch_stopped"

    async def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), 2)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
