import asyncio
import hashlib
import json
import subprocess
from pathlib import Path

from mock_ipc import pcm, recognized, silk, voice_fixture
from test_p2_runner import Rig
from remote.media import (OPUS, SILK, SPEECH, MiB, check_wav, ogg, read_artifact,
                          silk_duration, transcribe)
from remote.store import millis
from remote.wechat_client import IPCError


def opus():
    # Mono Opus silence, 20 ms per packet.
    return OPUS+b"\0"*3+(b"\x03\x00\xf8\xff\xfe"*50)


class MediaCases(Rig):
    async def test_voice_after_ack_no_control_interpretation(self):
        self.media.recognize = recognized
        self.m.tamper = voice_fixture
        self.new("语音",ack=False,type=34)
        self.assertIsNone(self.schedule.claim())
        self.assertFalse(self.m.voice_queries)
        self.accept(self.row("outbox"))
        turn = self.schedule.claim()
        await turn.execute()
        self.assertEqual(self.row("turns")["state"],"SUCCEEDED")
        self.assertEqual(self.calls()[0]["prompt"],"/cancel")
        query, = self.m.voice_queries
        t = self.row("inbox")["create_s"]
        self.assertEqual((query["since"],query["until"]),(t-1,t+1))
        self.assertFalse(list(self.m.stage.iterdir()))
        self.assertFalse(list(self.m.runtime.rglob("*.wav")))

    async def test_ambiguous_wrapper_digest_and_transcript_fail_closed(self):
        self.media.recognize = recognized
        for fault in ("duplicate","local","kind","sha256","bytes","short","blank","truncated","ambiguous","missing"):
            def damage(root,extra):
                voice_fixture(root,extra)
                if not root["query"]["include_media"]:
                    return
                row = next(r for r in root["messages"] if r["svr_id"]==str(self.sid))
                att = row["attachments"][0]
                if fault=="local":
                    root["messages"][0]["local_id"] = row["local_id"]
                if fault=="duplicate":
                    root["messages"][0]["svr_id"] = row["svr_id"]
                if fault=="kind":
                    att["kind"] = "file"
                if fault in ("sha256","bytes"):
                    att["original_"+fault] = 1
                if fault=="short":
                    extra[att["original_path"]] = silk()[:-1]
                if fault=="missing":
                    del extra[att["viewable_path"]]
            self.ingest("垫行",is_self=False)
            self.m.tamper = damage
            if fault in ("blank","truncated","ambiguous"):
                self.media.recognize = lambda _:dict(status="ok",final=True,text=" " if fault=="blank" else "abc",
                                                     ambiguous=fault=="ambiguous",truncated=fault=="truncated")
            with self.subTest(fault=fault):
                result = await self.execute("语音",type=34)
                self.assertEqual(result["state"],"FAILED")
                self.assertIn("改发文字",self.store.get(self.row("outbox")["payload_ref"]).decode())
                self.assertFalse(list(self.m.stage.iterdir()))
                self.assertFalse(self.calls())

    async def test_real_ffmpeg_and_packet_validation(self):
        self.assertEqual(silk_duration(silk()),1000)
        for bad in (silk()[:-1],silk()+b"\x00",b"bad",SILK+b"\0\0",SILK+b"\x03\0x"):
            with self.assertRaises(ValueError):
                silk_duration(bad)
        with self.assertRaises(ValueError):
            transcribe((silk(),pcm(320)),self.m.root,960,recognized)
        for bad in (opus()[:-1],opus()[:12]+b"X"+opus()[13:],OPUS,OPUS+bytes(6),opus()+b"\xff"):
            with self.assertRaises(ValueError):
                ogg(bad,960)
        with self.assertRaises(ValueError):
            ogg(opus(),480)
        self.assertEqual(ogg(opus(),960)[1],16000)
        result = await asyncio.to_thread(transcribe,(opus(),None),self.m.root,960,recognized)
        self.assertEqual(result,"/cancel")
        self.assertFalse(list(self.m.root.rglob("*.ogg")))

    async def test_helper_no_input_no_authorization_request(self):
        proc = await asyncio.to_thread(subprocess.run,[str(SPEECH)],cwd=self.m.root,
                                       stdout=subprocess.PIPE,check=True,timeout=5)
        self.assertEqual(json.loads(proc.stdout)["status"],"unavailable")

    def asset(self, turn, kind, data, name="test.bin", duration=None):
        path = self.media.directory(turn.id)/name
        path.write_bytes(data)
        self.media.authorize(turn.id,"art",kind,name,hashlib.sha256(data).hexdigest(),duration)
        output = dict(text="说明",artifacts=[dict(kind=kind,id="art")],followup=False)
        return output

    def enqueue(self, turn, output):
        prepared = self.media.prepare(turn.id,output,self.bridge.client.service)
        with self.store.transaction():
            self.media.enqueue(turn.task,turn.id,millis(),False,prepared)
        return self.row("outbox")

    async def deliver(self, row):
        payload = self.store.get(row["payload_ref"])
        await self.media.deliver(self.bridge,row,payload)

    async def test_no_capability_strict_default_and_long_text(self):
        self.new("example")
        turn = self.schedule.claim()
        output = self.asset(turn,"file",b"x")
        client = self.bridge.client
        self.media.paired = False
        self.assertFalse(self.media.prepare(turn.id,output,client.service)[1])
        self.media.paired = True
        await self.m.start()
        self.bridge.client = self.m.factory()
        output["text"] = "文"*6000
        self.enqueue(turn,output)
        self.assertGreater(self.row("outbox")["part"],1)
        self.assertIsNone(self.row("outbox","kind='MEDIA'"))
        self.assertFalse(self.m.media_sent)

    async def test_staged_markdown_lease_and_cooldown(self):
        turn = await self.execute("long")
        self.assertEqual(turn["state"],"SUCCEEDED")
        media = self.row("outbox")
        self.assertEqual(media["kind"],"MEDIA")
        description = self.row("outbox","out_id=?",media["depends_on"])
        self.assertEqual(self.box.next(millis()+2000)[0]["out_id"],description["out_id"])
        self.accept(description)
        self.assertGreater(self.box.next(millis())[1],0)
        before = millis()
        await self.deliver(media)
        lease = self.row("leases")
        sent, = self.m.media_sent
        path = Path(sent["staged_path"])
        self.assertEqual(sent["file_name"],"[AG] result.md")
        self.assertEqual(path.read_text(),"汉"*5000)
        self.assertGreaterEqual(lease["not_before_ms"],before+600000)
        self.assertFalse(self.media.release(path.parent.parent,lease["batch"],before,True))
        self.assertFalse(self.media.release(path.parent.parent,lease["batch"],before+700000))
        self.assertTrue(self.media.release(path.parent.parent,lease["batch"],before+700000,True))
        self.assertFalse(path.exists())

    async def test_failed_upload_does_not_retry_task(self):
        await self.execute("long")
        row = self.row("outbox")
        self.accept(self.row("outbox","out_id=?",row["depends_on"]))
        self.m.plans["send-media"].append((502,dict(ok=False,error="ambiguous")))
        attempt = self.box.claim(row,millis(),self.epoch)
        with self.assertRaises(IPCError) as error:
            await self.deliver(row)
        self.assertEqual(self.box.finish(row,attempt,millis(),error.exception),"UNKNOWN")
        self.assertEqual(self.row("leases")["state"],"UNKNOWN")
        self.assertEqual(self.row("turns")["state"],"SUCCEEDED")
        self.assertIsNone(self.schedule.claim())
        self.assertEqual(len(self.calls()),1)

    async def test_host_grant_integrity_and_limits(self):
        self.new("test")
        turn = self.schedule.claim()
        data = b"example"
        output = self.asset(turn,"image",data)
        folder = self.media.directory(turn.id)
        item = self.media.grants[turn.id,"art"]
        self.assertEqual(read_artifact(folder,item),len(data))
        path = folder/item["name"]
        for name in ("../escape","/tmp/file","foo/bar","."):
            with self.assertRaises(ValueError):
                read_artifact(folder,dict(item,name=name))
        path.unlink()
        path.symlink_to(self.m.wal)
        with self.assertRaises(OSError):
            read_artifact(folder,item)
        path.unlink()
        path.write_bytes(b"other")
        with self.assertRaises(ValueError):
            self.media.prepare(turn.id,output,self.bridge.client.service)
        for kind,limit in [("file",200),("image",50),("video",200)]:
            with path.open("wb") as f:
                f.truncate(limit*MiB+1)
            with self.assertRaisesRegex(ValueError,"unsafe artifact"):
                read_artifact(folder,dict(item,kind=kind))
        with self.assertRaises(ValueError):
            silk_duration(SILK+b"\x01\x00x"*3001)

    async def test_unregistered_artifact_never_emitted(self):
        turn = await self.execute("artifact")
        self.assertEqual(turn["state"],"SUCCEEDED")
        self.assertIn("未投递",self.store.get(self.row("outbox")["payload_ref"]).decode())
        self.assertIsNone(self.row("outbox","kind='MEDIA'"))

    async def test_native_voice_persistent_fence_and_fallback(self):
        self.new("audio")
        turn = self.schedule.claim()
        output = self.asset(turn,"voice",silk(),"answer.silk",1000)
        self.media.native_voice = True
        row = self.enqueue(turn,output)
        self.accept(self.row("outbox","out_id=?",row["depends_on"]))
        self.assertEqual(self.store.source()["voice_fence"],1)
        await self.deliver(row)
        self.assertIn("voice_silk_base64",self.m.media_sent[0])
        self.ingest("语音",type=34)
        self.assertEqual(self.row("inbox")["disposition"],"QUARANTINE")

    async def test_audio_summary_file_and_video(self):
        for kind,name,data,dur in [("voice","audio.silk",silk(),1000),("video","video.mp4",b"fixture",10),
                                   ("image","figure.png",b"fixture",None)]:
            self.new("file")
            turn = self.schedule.claim()
            output = self.asset(turn,kind,data,name,dur)
            row = self.enqueue(turn,output)
            self.accept(self.row("outbox","out_id=?",row["depends_on"]))
            self.m.limit_calls.clear()
            await self.deliver(row)
            sent = self.m.media_sent[-1]
            self.assertEqual(sent["kind"],"file" if kind=="voice" else kind)
            if kind=="voice":
                self.assertEqual(sent["file_name"],"[AG] audio.silk")
            if kind=="video":
                self.assertEqual(sent["duration_sec"],dur)
            self.db.execute("UPDATE turns SET state='SUCCEEDED' WHERE turn_id=?", (turn.id,))
        self.assertEqual(self.store.source()["voice_fence"],0)

    async def test_inbound_image_phone_extract_add_dir_followup_and_cleanup(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00"*32
        sha = hashlib.sha256(png).hexdigest()
        def img_fixture(root, extra):
            if not root["query"]["include_media"]:
                return
            for row in root["messages"]:
                if row["type"] == 3:
                    path = f"attachments/images/00001_svr{row['svr_id']}.png"
                    extra[path] = png
                    row["attachments"] = [dict(
                        kind="image", source_status="ok",
                        original_path=path, original_bytes=len(png), original_sha256=sha,
                        viewable_path=path, viewable_bytes=len(png), viewable_sha256=sha,
                    )]
        self.m.tamper = img_fixture
        result = await self.execute("[图片]", type=3, is_self=False, status=3, raw_content="<msg/>")
        self.assertEqual(result["state"], "SUCCEEDED")
        call = self.calls()[-1]
        self.assertIn("--add-dir", call["argv"])
        self.assertIn("image.png", call["prompt"])
        self.assertFalse(list(self.media.inbound.iterdir()))
        # Image turn opens 60s followup window automatically
        self.assertEqual(self.row("outbox")["kind"], "FOLLOWUP")
        # Invalid image magic fails closed without launching agy
        bad = b"wxgf_not_decoded_bytes"
        bad_sha = hashlib.sha256(bad).hexdigest()
        def bad_fixture(root, extra):
            if not root["query"]["include_media"]:
                return
            for row in root["messages"]:
                if row["type"] == 3:
                    path = f"attachments/images/00001_svr{row['svr_id']}.wxgf"
                    extra[path] = bad
                    row["attachments"] = [dict(
                        kind="image", source_status="ok",
                        original_path=path, original_bytes=len(bad), original_sha256=bad_sha,
                        viewable_path=path, viewable_bytes=len(bad), viewable_sha256=bad_sha,
                    )]
        self.m.tamper = bad_fixture
        before_calls = len(self.calls())
        failed = await self.execute("[图片]", type=3, is_self=False, status=3, raw_content="<msg/>")
        self.assertEqual(failed["state"], "FAILED")
        self.assertEqual(len(self.calls()), before_calls)
        self.assertIn("图片读取失败", self.store.get(self.row("outbox")["payload_ref"]).decode())
        self.assertFalse(list(self.media.inbound.iterdir()))
