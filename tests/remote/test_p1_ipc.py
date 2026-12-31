import asyncio
import dataclasses
import time
import unittest

from mock_ipc import Mock, message, write_json
from remote.identity import Identity, Unverified
from remote.wechat_client import Gap, IPCError, Saturated, windows


class IPC(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.m = Mock()
        self.addAsyncCleanup(self.m.close)
        await self.m.start()

    async def test_secure_discovery_anchor_and_strict_v1(self):
        m = self.m
        m.state.chmod(0o644)
        with self.assertRaises(Unverified):
            m.factory()
        write_json(m.state, {**m.meta, "host": "other.invalid"})
        with self.assertRaises(Unverified):
            m.factory()
        write_json(m.state, {**m.meta, "port": True})
        with self.assertRaises(ValueError):
            m.factory()
        write_json(m.state, m.meta)
        original = m.root/"copy"
        m.state.rename(original)
        m.state.symlink_to(original)
        with self.assertRaises(OSError):
            m.factory()
        m.state.unlink()
        original.rename(m.state)
        c = m.factory()
        self.assertNotIn(m.meta["token"], repr(c.service))
        m.proof = False
        with self.assertRaises(Unverified):
            await m.identity.verify(c, await c.status())
        supervised = dataclasses.replace(m.identity, supervised_v1=True)
        self.assertEqual(await supervised.verify(c, await c.status()), m.identity.directory())
        with self.assertRaises(Unverified):
            await supervised.verify(c, {**(await c.status()), "account_id": "OTHER"})
        m.proof = True
        with self.assertRaises(Unverified):
            await dataclasses.replace(m.identity, anchor_svr="111").verify(c, await c.status())
        m.guards = False
        with self.assertRaises(Unverified):
            await c.status()
        with self.assertRaises(Unverified):
            Identity(m.root/"unknown", "1", 1)

    async def test_real_zip_numeric_precision_cleanup_and_corruption(self):
        m = self.m
        now = int(time.time())
        m.push(message("9223372036854775807", when=now, type=34,
                       attachments=[dict(index=1, svr_id=9223372036854775807, local_id=7,
                                         kind="voice", source_status="missing", error="mock")]))
        c = m.factory()
        rows = await c.export(now,now,10)
        self.assertEqual(rows[0]["svr_id"], "9223372036854775807")
        self.assertEqual(rows[0]["attachments"][0]["svr_id"], 9223372036854775807)
        self.assertEqual(rows[0]["sort_seq"],9223372036854775000)
        m.plans["export"].append("corrupt")
        with self.assertRaises(ValueError):
            await c.export(now,now,10)
        for mutate in (lambda r,x:x.update({"foo/messages.json":b"{}"}),
                       lambda r,x:x.update({"../escape":b"!"}),
                       lambda r,x:r["conversation"].update(id="filehelper"),
                       lambda r,x:r["conversation"].update(is_chatroom=True),
                       lambda r,x:r["messages"][0].update(sort_seq=1.0),
                       lambda r,x:r["messages"][0].update(svr_id=9223372036854775807),
                       lambda r,x:r["stats"].update(message_count=99)):
            m.tamper = mutate
            with self.assertRaises(ValueError):
                await c.export(now,now,10)
        self.assertFalse(list(m.stage.iterdir()))
        m.tamper = None
        m.plans["cleanup"].append("orphan")
        await c.export(now,now,10)
        self.assertEqual(c.cleanup_failures,{next(m.stage.iterdir()).name})

    async def test_status_timeout_and_http_failures(self):
        c = self.m.factory()
        self.m.delay = .15
        with self.assertRaises(asyncio.TimeoutError):
            await c.status(timeout=.035)
        self.m.delay = 0
        for n in (409,422,401,429,502,503):
            self.m.plans["export"].append((n,{"ok":False,"error":"mock"}))
            with self.assertRaises(IPCError) as err:
                await c.export(1,2,512)
            self.assertEqual(err.exception.status, n)

    async def test_split_saturated_second_and_overlapping_boundaries(self):
        m = self.m
        now = int(time.time())
        m.rows = [message(i+1, when=now+i) for i in range(15)]
        result = [row["svr_id"] async for _,_,rows in windows(m.factory(),now,now+14,4) for row in rows]
        self.assertEqual(result,[str(i+1) for i in range(15)])
        class Full:
            async def export(self, *args):
                raise Saturated()
        with self.assertRaises(Gap) as gap:
            async for _ in windows(Full(),now,now+1):
                self.fail("truncated page")
        self.assertEqual(gap.exception.second,now)

    async def test_wait_login_event_wake_replacement_and_review(self):
        m = self.m
        m.logged_in = False
        await m.run()
        await m.until(lambda:m.bridge.state=="WAIT_LOGIN")
        await asyncio.sleep(.25)
        self.assertEqual(m.counts,{"status":1})
        m.logged_in = True
        m.push(message(5))
        await m.until(lambda:m.bridge.ready.is_set())
        self.assertFalse(m.sent)
        prior = m.bridge.client.service.epoch
        await m.start()
        await m.until(lambda:m.bridge.state=="ONLINE" and m.bridge.client.service.epoch!=prior)
        await m.until(lambda:m.bridge.metrics["scans"]>=2)
        m.rows.append(message(877))
        now = int(time.time())
        result = await m.bridge.control(dict(op="reconcile", since=now-10, until=now, review_only=True))
        self.assertEqual(result["unseen"],1)
        self.assertFalse(m.sent)
        with self.assertRaises(ValueError):
            await m.bridge.control(dict(op="reconcile", since=now-10, until=now))
        for reason in ("dropped","root_changed","backpressure","wake","broken_sequence"):
            prior = m.bridge.metrics["scans"]
            m.bridge.on_event("wake" if reason=="wake" else "rescan","all",reason)
            await m.until(lambda:m.bridge.metrics["scans"]>prior)
        await m.bridge.control({"op":"disable"})
        self.assertTrue(m.bridge.stop.is_set())

    async def test_repeated_conflict_circuit_breaker_and_tcc(self):
        m = self.m
        m.plans["status"].extend([(503,dict(ok=False,error="too_many_connections"))]*2)
        await m.run()
        await m.until(lambda:m.bridge.failures==2)
        self.assertEqual(m.bridge.state,"DEGRADED")
        self.assertIsNone(m.bridge.retry_at)
        m.bridge.on_event("dirty","message","vnode")
        await asyncio.sleep(.35)
        self.assertEqual(m.counts["status"],2)
        m.bridge.on_event("denied","all","watch_failed")
        m.bridge.on_event("dirty","server","vnode")
        self.assertEqual(m.bridge.state,"TCC_BLOCKED")
        self.assertFalse(m.bridge.allowed)

    async def test_stale_status_response_cannot_authorize(self):
        m = self.m
        m.delay = .15
        await m.run()
        await asyncio.wait_for(m.changed.wait(),2)
        m.bridge.on_event("denied","all","watch_failed")
        await asyncio.sleep(.25)
        self.assertEqual(m.bridge.state,"TCC_BLOCKED")
        self.assertEqual(m.counts["export"],0)

    async def test_stale_client_rejected_before_connection_and_policy_delete(self):
        m = self.m
        await m.run()
        await asyncio.wait_for(m.bridge.ready.wait(),3)
        self.assertTrue(m.bridge.allowed)
        m.policy_file.unlink()
        m.bridge.on_event("rescan","policy","vnode")
        self.assertFalse(m.bridge.allowed)
        old = m.factory()
        await m.start()
        with self.assertRaises(Unverified):
            await old.status()
        self.assertFalse(m.sent)
