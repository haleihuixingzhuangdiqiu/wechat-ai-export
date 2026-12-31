import asyncio
import json
import os
import sqlite3
import unittest

from mock_ipc import BIN, Mock
from remote.event_source import Batch, Frames, Watch


class Timing(unittest.TestCase):
    def test_coalesce_cap_and_dirty_during_read(self):
        b = Batch()
        b.dirty(1)
        self.assertAlmostEqual(b.deadline(), 1.035)
        b.dirty(1.03)
        self.assertAlmostEqual(b.deadline(), 1.050)
        first = b.begin(1.050)
        b.dirty(1.060)
        b.finish(first, False)
        self.assertAlmostEqual(b.deadline(), 1.095)
        second = b.begin(1.095)
        b.finish(second, False)
        self.assertAlmostEqual(b.deadline(), 1.260)
        b.finish(b.begin(1.260), False)
        self.assertIsNone(b.deadline())
        b.dirty(1.3)
        self.assertAlmostEqual(b.deadline(), 1.760)
        b.finish(b.begin(1.76), True, unstable=True)
        self.assertIsNotNone(b.deadline())

    def test_gap_bad_frames_and_dropped_signals(self):
        frames = Frames()
        def send(i, **changes):
            data = dict(epoch="w", seq=i, kind="dirty", scope="message", reason="vnode", v=1)
            data.update(changes)
            return frames.feed(json.dumps(data).encode()+b"\n")
        self.assertEqual(send(1)[0], "dirty")
        self.assertEqual(send(3)[0], "rescan")
        self.assertEqual(send(2)[0], "rescan")
        self.assertEqual(send(3, epoch="w2")[0], "rescan")
        for data in [b"x\n", b"x"*4100, b"{}\n"]:
            self.assertEqual(frames.feed(data)[0], "rescan")
        for i, reason in enumerate(("MustScanSubDirs","UserDropped","KernelDropped",
                                    "EventIdsWrapped","RootChanged","backpressure"),4):
            self.assertEqual(send(i, epoch="w2", kind="rescan",scope="all",reason=reason)[:2],
                             ("rescan","all"))


class NativeEvents(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock = Mock()
        self.addAsyncCleanup(self.mock.close)
        self.watch = Watch(BIN, self.mock.message_dir, self.mock.service)
        self.events = self.watch.events()
        self.addAsyncCleanup(self.events.aclose)
        ready = await self.expect("all", "ready")
        self.assertIn("kqueue", ready[2])

    async def expect(self, scope, kind=None):
        async def work():
            async for event in self.events:
                if event[1] == scope and (event[0] == kind if kind else event[0] in ("dirty","rescan")):
                    return event
            raise AssertionError("watch stopped")
        return await asyncio.wait_for(work(), 3)

    async def test_real_vnode_overwrite_truncate_replace_and_shard(self):
        root = self.mock.message_dir
        for name in ("message_0.db-shm","biz_message_0.db","media_0.db","message_fts.db",
                     "message_2.db-wal.bak","message_x.db"):
            (root/name).write_bytes(b"ignored")
        # No pending frame for an unrelated directory modification.
        await asyncio.sleep(.15)
        self.assertFalse(self.watch.process.stdout._buffer)
        f = self.mock.wal
        with f.open("r+b", buffering=0) as out:
            out.write(b"xyz")
            await self.expect("message")
            out.truncate(0)
            await self.expect("message")
        f.unlink()
        await self.expect("message")
        f.write_bytes(b"new")
        await self.expect("message")
        other = root/"message_1.db-wal"
        f.rename(other)
        await self.expect("message")
        with other.open("r+b", buffering=0) as out:
            out.write(b"top")
        await self.expect("message")
        self.assertEqual(self.watch.restarts, 0)

    async def test_sqlite_checkpoint_and_atomic_service(self):
        db = sqlite3.connect(self.mock.message_dir/"message_4.db")
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE events(id)")
            db.execute("INSERT INTO events VALUES(1)")
            db.commit()
            await self.expect("message")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await self.expect("message")
        finally:
            db.close()
        temp = self.mock.service/"server.tmp"
        temp.write_bytes(b"{}")
        temp.replace(self.mock.state)
        await self.expect("server")
        temp.write_bytes(b"{}")
        temp.replace(self.mock.state)
        await self.expect("server")
        self.mock.policy_file.write_bytes(b"{}")
        await self.expect("policy")

    async def test_one_restart_then_stop(self):
        for n in range(2):
            self.watch.process.kill()
            if n == 0:
                self.assertEqual((await self.expect("all", "rescan"))[2], "eof")
                await self.expect("all", "ready")
        self.assertEqual((await self.expect("all", "error"))[2], "watch_stopped")
        self.assertEqual(self.watch.restarts, 1)

    async def test_closed_stdout_exits_without_writes(self):
        reader, writer = os.pipe()
        proc = await asyncio.create_subprocess_exec(*self.watch.argv, stdout=writer,
                                                    stderr=asyncio.subprocess.DEVNULL)
        os.close(writer)
        try:
            await asyncio.wait_for(asyncio.to_thread(os.read, reader, 4096), 3)
            os.close(reader)
            self.assertEqual(await asyncio.wait_for(proc.wait(), 3), 0)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
