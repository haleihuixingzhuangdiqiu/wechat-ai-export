import asyncio
import errno
import hashlib
import json
import os
import plistlib
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mock_ipc import BASE, Mock, message, write_json
from remote.health import LABEL, RUNTIME, fallback, preflight, report
from remote.daemon import Bridge
from remote.host import Broker, NativeClient
from remote.identity import OWNER, Unverified
from remote.store import Store, millis
from scripts.remote_deploy import Location


def fake_home():
    assert os.environ.get("WXREMOTE_TEST_ONLY")=="1"
    return tempfile.TemporaryDirectory(dir="/private/tmp")


class Deployment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = fake_home()
        cls.launcher = Path(cls.build.name)/"fixture"
        subprocess.run(["/usr/bin/clang","-arch","arm64","-fobjc-arc","-fblocks","-Wall","-Wextra",
            "-DWXREMOTE_EMBEDDED","-DWXREMOTE_FIXTURE","-framework","Foundation","-framework","AppKit",
            "-framework","CoreServices",*(BASE/"remote/native"/f for f in
            ("container_access.m","watch.m","launcher.m")),"-o",cls.launcher],check=True)
        cls.addClassCleanup(cls.build.cleanup)

    def setUp(self):
        tmp = fake_home()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.loc = Location(self.home)
        self.root = self.home/RUNTIME
        self.root.mkdir(mode=0o700,parents=True)
        self.env = dict(HOME=str(self.home),WXREMOTE_TEST_ONLY="1",PATH="/usr/bin:/bin")

    def launch(self, mode="preflight-only", **env):
        p = subprocess.run([self.launcher,mode,"--launch-agent"],cwd=self.home,env=dict(self.env,**env),
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=8)
        return p.returncode,json.loads(p.stdout)

    def container(self):
        data = self.home/"Library/Containers/com.tencent.xinWeChat/Data"
        self.messages = data/f"Documents/xwechat_files/{OWNER}_0000/db_storage/message"
        self.stage = data/"tmp/wxheadless_exports"
        self.upload = data/"tmp/wxheadless_uploads"
        self.service = self.loc.policy.parent
        for path in (self.messages,self.service,self.stage,self.upload):
            path.mkdir(mode=0o700,parents=True)
        (self.messages/"message_0.db").write_bytes(b"dummy")
        self.server = self.service/"server.json"
        write_json(self.server,dict(staging_dir=str(self.stage),upload_dir=str(self.upload),token="hidden"))
        self.server.chmod(0o600)

    def test_missing_and_tcc_are_not_ready_and_no_lock(self):
        rc,s = self.launch()
        self.assertEqual((rc,s["access"]),(77,"missing"))
        rc,s = self.launch("run",WXREMOTE_DENY="1")
        self.assertEqual((rc,s["access"]),(77,"tcc_blocked"))
        self.assertFalse((self.root/"bridge.lock").exists())
        snap = self.root/"launcher-health.json"
        self.assertEqual(stat.S_IMODE(snap.stat().st_mode),0o600)
        h = fallback(self.root,True)
        self.assertTrue(h["loaded"])
        self.assertEqual(h["access"],"tcc_blocked")
        self.assertFalse(h["ready"] or h["running"] or h["lock_owned"])

    def test_runtime_access_failure_reaps_child_and_replaces_success_snapshot(self):
        self.container()
        for err,access in (("EPERM","tcc_blocked"),("EACCES","permission_denied")):
            with self.subTest(err=err):
                p = subprocess.run([self.launcher,"run","--launch-agent"],cwd=self.home,
                                   env=dict(self.env,WXREMOTE_WATCH_ERROR=err),
                                   capture_output=True,timeout=8)
                self.assertEqual(p.returncode,77,p.stderr)
                self.assertTrue((self.home/"child.pid").exists(),
                                (p.stdout,p.stderr,fallback(self.root,True)))
                pid = int((self.home/"child.pid").read_text())
                self.assertEqual((self.home/"child.stopped").read_text(),str(pid))
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid,0)
                report = fallback(self.root,True)
                self.assertEqual((report["access"],report["last_error"]),(access,access))
                self.assertFalse(report["running"] or report["ready"])
                (self.messages/"message_1.db-wal").unlink()
                for name in ("child.pid","child.stopped"):
                    (self.home/name).unlink()

    def test_real_native_probe_read_only_no_wal_and_symlink_refusal(self):
        self.container()
        _,s = self.launch()
        self.assertEqual(s["access"],"ok")
        self.assertEqual(s["checks"]["wal"],"missing")
        self.assertNotIn("hidden",json.dumps(s))
        self.assertNotIn(str(self.home),json.dumps(s))
        self.assertFalse((self.root/"bridge.lock").exists())
        self.assertEqual(list(self.stage.iterdir()),[])
        wal = self.messages/"message_1.db-wal"
        wal.symlink_to(self.server)
        _,s = self.launch()
        self.assertEqual(s["access"],"permission_denied")
        wal.unlink()
        wal.write_bytes(b"test")
        (self.messages/"message_fts.db").symlink_to(self.server)
        _,s = self.launch()
        self.assertEqual(s["checks"]["wal"],"ok")
        self.assertEqual(wal.read_bytes(),b"test")
        self.upload.rmdir()
        self.upload.symlink_to(self.stage)
        self.assertEqual(self.launch()[1]["access"],"permission_denied")
        self.server.unlink()
        self.server.symlink_to(wal)
        self.assertEqual(self.launch()[1]["checks"]["server"],"permission_denied")

    def test_launcher_denial_and_no_arbitrary_arguments(self):
        with patch("remote.health.subprocess.run",side_effect=PermissionError(errno.EPERM,"no")):
            h = preflight(self.launcher)
        self.assertEqual(h["access"],"tcc_blocked")
        self.assertFalse(h["ready"])
        p = subprocess.run([self.launcher,"preflight-only",str(self.home)],env=self.env,cwd=self.home)
        self.assertEqual(p.returncode,64)

    def test_stale_success_and_health_dimensions(self):
        path = self.root/"launcher-health.json"
        write_json(path,dict(launch_id="previous",access="ok",checked_at=500,running=True,
                             lock_owned=True,ready=True,watcher="kqueue+fsevents"))
        path.chmod(0o600)
        self.assertEqual(fallback(self.root,True,now=561)["last_error"],"stale_snapshot")
        self.assertFalse(fallback(self.root,True,now=501)["ready"])
        good = dict(registered=True,running=True,lock_owned=True,identity="verified",access="ok",
                    watcher="kqueue+fsevents",ipc="online",policy="ready")
        self.assertTrue(report(**good)["ready"])
        for delta in (dict(access="tcc_blocked"),dict(ipc="offline"),dict(ipc="wait_login"),
                      dict(lock_owned=False),dict(policy="blocked"),dict(identity="unverified"),
                      dict(watcher="kqueue"),dict(running=False)):
            self.assertFalse(report(**dict(good,**delta))["ready"])
        self.assertEqual(report(**dict(good,policy="blocked"))["last_error"],"policy_blocked")

    def test_cli_control_fields_without_live_service(self):
        for args in (["health"],["doctor","--recheck","--no-send"],["preflight-only"]):
            # Isolate launchctl as well as the control endpoint from the real user session.
            code = ('import sys,runpy,unittest.mock as m;sys.path.insert(0,sys.argv[1]);sys.argv=sys.argv[2:];'
                    'p=m.patch("remote.health.loaded",return_value=False);p.start();'
                    'runpy.run_path(sys.argv[0],run_name="__main__")')
            p = subprocess.run([sys.executable,"-B","-c",code,str(BASE),str(BASE/"cli/wxremote"),*args,"--json"],
                               env=self.env,cwd=self.home,capture_output=True)
            data = json.loads(p.stdout)
            self.assertTrue(set("loaded running lock_owned access watcher ipc identity policy last_error checked_at".split())
                            <=data.keys())
            self.assertFalse(data["ready"])

    def test_dry_runs_do_not_touch_home(self):
        before = set(self.home.rglob("*"))
        for action,flag in (("install",["--with-global-config"]),("cutover",[]),
                            ("cutover",["--rollback"]),("uninstall",[])):
            p = subprocess.run(["/bin/bash",BASE/f"scripts/{action}_remote.sh","--dry-run",*flag],
                         cwd=self.home,env=self.env,capture_output=True,check=True)
            result = json.loads(p.stdout)
            self.assertEqual((result["writes"],result["signals"],result["starts"]),(0,0,0))
        self.assertEqual(set(self.home.rglob("*")),before)

    def test_plist_uses_fixed_absolute_program_and_no_polling(self):
        obj = plistlib.loads(self.loc.agent("run"))
        self.assertEqual(obj["Label"],LABEL)
        self.assertEqual(obj["ProgramArguments"],[str(self.loc.binary),"run","--launch-agent"])
        self.assertTrue(obj["RunAtLoad"])
        self.assertFalse(obj["KeepAlive"])
        self.assertEqual(obj["ThrottleInterval"],30)
        self.assertFalse({"StartInterval","StartCalendarInterval"} & obj.keys())
        app = BASE/"build/remote/WXRemoteBridge.app"
        info = plistlib.loads((app/"Contents/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"],LABEL)
        self.assertEqual(info["CFBundleExecutable"],"WXRemoteBridge")
        subprocess.run(["/usr/bin/codesign","--verify","--strict","--deep",app],check=True)


class Transport(unittest.IsolatedAsyncioTestCase):
    async def test_policy_dirty_while_export_busy_cancels_stale_writes_and_recovers(self):
        m = Mock()
        self.addAsyncCleanup(m.close)
        m.store = Store(m.runtime,m.identity,m.root)
        tx,rx = socket.socketpair()
        self.addCleanup(tx.close)
        self.addCleanup(rx.close)
        with patch("remote.host.socket.socket",return_value=tx), patch("remote.host.os") as local:
            local.getppid.return_value = os.getpid()
            local.environ = {}
            host = Broker()
        self.addAsyncCleanup(host.close)
        reader,writer = await asyncio.open_connection(sock=rx)
        self.addCleanup(writer.close)
        policy = dict(enabled=True,allowlist=[OWNER])
        bridge = Bridge(m.store,host,None,lambda:host.policy,True)
        bridge.host,bridge.coverage,bridge.state = host,"kqueue+fsevents","ONLINE"
        host.policy_changed = bridge.reload_policy
        host.policy = policy
        bridge.reload_policy()
        self.assertTrue(bridge.allowed)

        async def take():
            return json.loads(await asyncio.wait_for(reader.readline(),2))["op"]

        def reply(data):
            writer.write(json.dumps(dict(data=data,length=0)).encode()+b"\n")

        try:
            export = asyncio.create_task(host.request("export",5))
            self.assertEqual(await take(),"export")
            stale = asyncio.create_task(host.request("send",5))
            await asyncio.sleep(0)
            stale.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await stale
            with self.assertRaises(asyncio.TimeoutError):
                await host.request("cleanup",.02)
            host.invalidate_policy()
            host.invalidate_policy()
            self.assertFalse(await host.refresh_policy(timeout=.02))
            self.assertTrue(host.policy_dirty)
            self.assertFalse(bridge.allowed)
            self.assertEqual(bridge.last_error,"policy_blocked")
            reply({"ok":True})
            await export
            self.assertEqual(await take(),"policy")
            refresh = host.policy_task
            reply(policy)
            await asyncio.wait_for(refresh,2)
            self.assertFalse(host.policy_dirty)
            self.assertTrue(bridge.allowed)
            self.assertIsNone(bridge.last_error)
            # No stale write or extra policy request before the next explicit request.
            check = asyncio.create_task(host.request("status",2))
            self.assertEqual(await take(),"status")
            reply({"ok":True})
            await check
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_native_zip_stream_integrity_and_finally(self):
        m = Mock()
        try:
            seen = []
            class Fake:
                async def request(self, op, timeout, **fields):
                    seen.append(op)
                    if op=="export":
                        fields["chat_id"]=OWNER
                        obj = m.export(fields)
                        blob = Path(obj.pop("zip_path")).read_bytes()
                        return obj,blob if len(seen)==1 else b"corrupt"
                    if op=="cleanup":
                        (m.stage/fields["filename"]).unlink()
                        return {},b""
                    raise AssertionError(op)
            client = NativeClient(Fake(),m.identity)
            t = m.anchor["create_time"]
            rows = await client.export(t,t,512)
            self.assertEqual(rows[0]["svr_id"],m.anchor["svr_id"])
            with self.assertRaises(ValueError):
                await client.export(t,t,512)
            self.assertEqual(seen,["export","cleanup","export","cleanup"])
            self.assertFalse(list(m.stage.iterdir()))
        finally:
            await m.close()

    async def test_standby_holds_inputs_and_doctor_no_send(self):
        m = Mock()
        try:
            await m.start()
            await m.run()
            m.bridge.enabled = False
            m.bridge.standby = True
            await m.until(m.bridge.ready.is_set)
            m.store.db.execute("UPDATE sources SET baseline_s=baseline_s-1")
            m.push(message(234))
            await m.until(lambda: m.store.db.execute("SELECT 1 FROM inbox WHERE svr_id='234'").fetchone())
            h = await m.bridge.control(dict(op="doctor",recheck=True,no_send=True))
            self.assertTrue(h["standby"] and h["lock_owned"])
            self.assertFalse(h["ready"])
            self.assertEqual(m.store.db.execute("SELECT count(*) FROM tasks").fetchone()[0],0)
            self.assertFalse(m.sent)
        finally:
            await m.close()
