import contextlib
import fcntl
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from mock_ipc import BASE, Ledger, Mock, message
from test_p4_deploy import fake_home
from remote.health import birth
from remote.store import Store, exclusive, millis
from scripts import remote_deploy as deploy


@contextlib.contextmanager
def legacy_fixture(folder):
    """Only this child in a fake HOME receives a real SIGTERM."""
    root = Path(folder)/"old"
    root.mkdir(mode=0o700)
    entry = root/"wxremote-bridge"
    entry.write_text("""import fcntl,signal,sys
from pathlib import Path
lock=Path(__file__).with_name('bridge.lock')
with lock.open('a') as f:
    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    def stop(sig,frame):
        print("clean exit",flush=True)
        sys.exit(0)
    signal.signal(signal.SIGTERM,stop)
    print("locked",flush=True)
    signal.pause()
""")
    proc = subprocess.Popen([sys.executable,"-B",entry],cwd=root,stdout=subprocess.PIPE,
                            env=dict(HOME=str(root)),text=True)
    try:
        assert proc.stdout.readline().strip()=="locked"
        info = deploy.Owner(proc.pid,os.getuid(),birth(proc.pid),sys.executable,str(entry))
        lock = root/"bridge.lock"
        yield proc,entry,lock,info,deploy.lock_inode(lock)
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=3)
        proc.stdout.close()


def handover_fixture(folder):
    with legacy_fixture(folder) as (child,entry,lock,expected,inode):
        def fixture_owner(path,program):
            assert path==lock and entry==program and birth(child.pid)==expected.started
            return expected
        try:
            with deploy.claim(lock,inode):
                raise AssertionError("two consumers")
        except BlockingIOError:
            pass
        deploy.stop_legacy(lock,entry,expected,inode,timeout=4,inspect=fixture_owner)
        assert child.wait(timeout=2)==0 and child.stdout.readline().strip()=="clean exit"
        with deploy.claim(lock,inode):
            assert deploy.lock_inode(lock)==inode
            with lock.open("rb") as other:
                try:
                    fcntl.flock(other.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                    raise AssertionError("second lock owner")
                except BlockingIOError:
                    pass


class ActivationWindow(Ledger,unittest.TestCase):
    def test_late_input_at_activation_second_is_never_executed(self):
        boundary = self.now//1000-1
        rows = [message(111,when=boundary),message(112,when=boundary+1)]
        self.store.ingest(rows,boundary+1,self.now,"e",review_through=boundary)
        self.ingest(*rows)
        self.assertEqual(self.count("tasks"),1)
        self.assertEqual(dict(self.db.execute(
            "SELECT svr_id,disposition FROM inbox WHERE svr_id IN ('111','112')")),
            {"111":"QUARANTINE","112":"INPUT"})


class Cutover(unittest.TestCase):
    def test_verified_term_same_inode_only_one_owner(self):
        with fake_home() as folder:
            handover_fixture(folder)

    def test_changed_owner_not_signalled(self):
        with fake_home() as folder,legacy_fixture(folder) as (child,entry,lock,expected,inode):
            with patch("scripts.remote_deploy.os.kill") as kill, self.assertRaises(deploy.Blocked):
                deploy.stop_legacy(lock,entry,expected,inode,inspect=lambda *_:None)
            kill.assert_not_called()
            self.assertIsNone(child.poll())

    def test_exit_during_handover_and_stale_inode(self):
        with fake_home() as folder,legacy_fixture(folder) as (child,entry,lock,expected,inode):
            child.terminate()
            child.wait(timeout=3)
            with patch("scripts.remote_deploy.os.kill") as kill,self.assertRaises((deploy.Blocked,OSError)):
                deploy.stop_legacy(lock,entry,expected,inode,inspect=lambda *_:None)
            kill.assert_not_called()
            with self.assertRaises(deploy.Blocked),deploy.claim(lock,(inode[0],inode[1]+1)):
                pass
            self.assertEqual(deploy.lock_inode(lock),inode)

    def test_rollback_fails_closed_after_ag_and_unknown(self):
        m = Mock()
        try:
            store = Store(m.runtime,m.identity,m.root)
            try:
                db = m.runtime/"state.sqlite3"
                self.assertTrue(deploy.rollback_allowed(db))
                with store.transaction():
                    store.outbox.queue("probe","测试回执",millis())
                row = store.db.execute("SELECT * FROM outbox").fetchone()
                self.assertTrue(store.get(row["payload_ref"]).startswith(b"[AG] "))
                n = store.outbox.claim(row,millis(),"fixture")
                self.assertFalse(deploy.rollback_allowed(db))
                store.outbox.finish(row,n,millis(),TimeoutError())
                self.assertFalse(deploy.rollback_allowed(db))
                store.db.execute("UPDATE outbox SET state='ACCEPTED'")
                self.assertFalse(deploy.rollback_allowed(db))
            finally:
                store.close()
        finally:
            m.temp.cleanup()

    def test_guarded_policy_change_backup_restore_external_edit(self):
        with fake_home() as folder:
            policy = Path(folder)/"policy.fixture"
            saved = Path(folder)/"original"
            raw = deploy.serialized(dict(enabled=True,allowlist=["filehelper","other"],min_interval_seconds=3,
                                         max_per_minute=10,preserve=True))
            deploy.atomic(policy,raw)
            deploy.atomic(saved,raw)
            with self.assertRaises(deploy.Blocked):
                deploy.apply_policy(policy,saved,False)
            self.assertEqual(policy.read_bytes(),raw)
            deploy.apply_policy(policy,saved,True)
            obj = json.loads(policy.read_bytes())
            self.assertEqual(obj["allowlist"],["filehelper","other",deploy.OWNER])
            self.assertEqual((obj["min_interval_seconds"],obj["max_per_minute"]),(1,20))
            self.assertTrue(obj["preserve"])
            self.assertEqual(stat.S_IMODE(policy.stat().st_mode),0o600)
            intended = policy.read_bytes()
            deploy.restore_policy(policy,saved)
            self.assertEqual(policy.read_bytes(),raw)
            policy.write_bytes(intended+b" ")
            with self.assertRaises(deploy.Blocked):
                deploy.restore_policy(policy,saved)
            with self.assertRaises(deploy.Blocked):
                deploy.apply_policy(policy,saved,True)
            self.assertEqual(policy.read_bytes(),intended+b" ")
            self.assertEqual(saved.read_bytes(),raw)

    def test_backup_state_and_uninstall_keep_external_edits(self):
        with fake_home() as folder,patch.dict(os.environ,HOME=folder):
            loc = deploy.Location(Path(folder))
            guards = loc.home/".gemini/config/hooks.json"
            guards.parent.mkdir(parents=True)
            guards.write_text('["icard-safety-guard","codex-review-guard","swarm-guard"]')
            original = guards.read_bytes()
            # Exercise file functions only. No install/cutover command or launchctl.
            deploy.install_files(loc,True)
            self.assertEqual(original,guards.read_bytes())
            self.assertTrue(loc.binary.is_file())
            self.assertTrue(loc.plist.is_file())
            self.assertFalse(loc.legacy.exists())
            history = loc.runtime/"state.sqlite3"
            history.write_bytes(b"history")
            rule = loc.home/".gemini/config/rules/wx-remote.md"
            rule.write_text("user edited")
            guards.write_bytes(original+b"\n")
            deploy.remove_files(loc)
            self.assertFalse(loc.plist.exists() or loc.app.exists())
            self.assertTrue((loc.runtime/"wxremote.json").exists())
            self.assertEqual(guards.read_bytes(),original+b"\n")
            self.assertEqual(rule.read_text(),"user edited")
            self.assertEqual(history.read_bytes(),b"history")

    def test_backup_before_stop_and_modified_legacy_refused(self):
        with fake_home() as folder:
            loc = deploy.Location(Path(folder))
            for path in (loc.data,loc.runtime,loc.plist.parent,loc.state.parent,loc.legacy.parent,loc.policy.parent):
                deploy.directory(path)
            for path in (loc.legacy,loc.state,loc.policy,loc.plist,loc.runtime/"wxremote.json"):
                deploy.atomic(path,b"fixture")
            info = deploy.Owner(1234,os.getuid(),"fixture","test","test")
            backup,record = deploy.backup(loc,info,(123,456))
            self.assertEqual(deploy.history(loc)[0],backup)
            loc.legacy.write_bytes(b"changed")
            with self.assertRaises(deploy.Blocked):
                deploy.atomic(loc.legacy,b"must not replace",before=record["hashes"]["entry"])
            self.assertEqual((backup/"entry").read_bytes(),b"fixture")
            self.assertEqual(loc.legacy.read_bytes(),b"changed")
