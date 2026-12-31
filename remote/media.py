"""Voice input and explicitly authorized attachments. No paths from model output."""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import stat
import struct
import subprocess
import tempfile
import uuid
import wave
from pathlib import Path

from .identity import private_dir, integer, Unverified
from .protocol import FOLLOWUP
from .store import millis, secure_root
from .wechat_client import MiB, decode, IPCError

BASE = Path(__file__).resolve().parents[1]
SPEECH = (BASE.parent/"Helpers/wxremote-speech" if BASE.name=="Resources"
          else BASE/"build/remote/wxremote-speech")
FFMPEG = "/usr/local/bin/ffmpeg"
OPUS = b"#!OPUS_RAW_V1"
SILK = b"#!SILK_V3"


def packets(data, pos, maximum, silk=False):
    chunks = []
    while pos < len(data):
        if pos+2 > len(data):
            raise ValueError("partial length")
        length, = struct.unpack_from("<H", data, pos)
        pos += 2
        if silk and length == 65535 and pos == len(data):
            break
        if not 1 <= length <= maximum or pos+length > len(data) or len(chunks) >= 24000:
            raise ValueError("invalid packet")
        chunks.append(data[pos:pos+length])
        pos += length
    if not chunks:
        raise ValueError("empty stream")
    return chunks


def silk_duration(data):
    start = int(data.startswith(b"\x02"))
    if not data.startswith(SILK, start):
        raise ValueError("unknown audio")
    # Only the 20 ms packet profile is admitted. Check decoded sample count too.
    ms = len(packets(data, start+len(SILK), 1024, True))*20
    if ms > 60000:
        raise ValueError("voice too long")
    return ms


def opus_samples(packet):
    # RFC 6716 §3.1, 3.2. Decode duration at the Ogg Opus 48 kHz clock.
    config, code = packet[0] >> 3, packet[0] & 3
    if len(packet) < 2 or packet[0] & 4:
        raise ValueError("expected mono Opus")
    size = ((480,960,1920,2880)[config % 4] if config < 12 else
            (480,960)[config % 2] if config < 16 else (120,240,480,960)[config % 4])
    count = (1,2,2,packet[1] & 63)[code]
    if (not count or size*count > 5760 or (code == 1 and len(packet) % 2 == 0)
            or (code >= 2 and len(packet) < 3)):
        raise ValueError("invalid Opus framing")
    return count*size


def page(number, flags, granule, payload):
    lace = b"\xff"*(len(payload)//255)+bytes([len(payload) % 255])
    raw = bytearray(struct.pack("<4sBBQIIIB", b"OggS", 0, flags, granule, 1, number, 0,
                                len(lace))+lace+payload)
    crc = 0
    for b in raw:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xffffffff
    struct.pack_into("<I", raw, 22, crc)
    return raw


def ogg(data, frame_samples):
    if len(data) < 19 or data[:13] != OPUS:
        raise ValueError("invalid Opus header")
    chunks = packets(data, 16, 1500)
    output = page(0, 2, 0, b"OpusHead"+struct.pack("<BBHIhB", 1,1,0,48000,0,0))
    output += page(1, 0, 0, b"OpusTags"+struct.pack("<II", 0,0))
    for n, chunk in enumerate(chunks, 1):
        if opus_samples(chunk) != frame_samples or n*frame_samples > 48000*60:
            raise ValueError("unverified packet duration")
        output += page(n+1, 4 if n == len(chunks) else 0, n*frame_samples, chunk)
    return bytes(output), len(chunks)*frame_samples//3


def check_wav(data, samples):
    if (len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE"
            or int.from_bytes(data[4:8], "little")+8 != len(data)):
        raise ValueError("partial WAV")
    with wave.open(io.BytesIO(data), "rb") as f:
        if (f.getnchannels(),f.getsampwidth(),f.getframerate(),f.getnframes()) != (1,2,16000,samples):
            raise ValueError("unsupported or incomplete PCM")
        if len(f.readframes(samples)) != 2*samples:
            raise ValueError("short PCM")


def image_ext(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    raise ValueError("unsupported image format")


def extract_image(z, rows, identity, source):
    targets = [r for r in rows if r["svr_id"] == source["svr_id"]]
    if (not source["local_id"] or not source["svr_id"] or len(targets) != 1
            or sum(r["local_id"] == source["local_id"] for r in rows) != 1):
        raise Unverified("ambiguous image wrapper")
    row = targets[0]
    if (row["local_id"] != source["local_id"] or row["type"] != 3 or not identity.sender(row)
            or row["create_time"] != source["create_s"] or "quote" in row
            or len(row.get("attachments", [])) != 1):
        raise Unverified("image identity")
    att = row["attachments"][0]
    if (att["kind"] != "image" or att.get("source_status") not in ("ok", "downloaded")
            or att.get("error")):
        raise ValueError("image unavailable")
    name = att["viewable_path"]
    n = integer(att["viewable_bytes"])
    if (not name.startswith("attachments/images/") or not 0 < n <= 50*MiB
            or z.getinfo(name).file_size != n):
        raise ValueError("image size or path")
    data = z.read(name)
    if len(data) != n or hashlib.sha256(data).hexdigest() != att["viewable_sha256"]:
        raise ValueError("image digest")
    return image_ext(data), data


def extract_voice(z, rows, identity, source):
    targets = [r for r in rows if r["svr_id"] == source["svr_id"]]
    if (not source["local_id"] or not source["svr_id"] or len(targets) != 1
            or sum(r["local_id"] == source["local_id"] for r in rows) != 1):
        raise Unverified("ambiguous voice wrapper")
    row = targets[0]
    if (row["local_id"] != source["local_id"] or row["type"] != 34 or not identity.sender(row)
            or row["create_time"] != source["create_s"] or "quote" in row
            or len(row.get("attachments", [])) != 1):
        raise Unverified("voice identity")
    att = row["attachments"][0]
    if (att["kind"] != "voice" or att.get("source_status") != "ok"
            or att.get("transcript_status") != "skipped_by_option" or att.get("error")):
        raise ValueError("voice unavailable")

    def read(key):
        name = att[key+"_path"]
        n = integer(att[key+"_bytes"])
        if (not name.startswith("attachments/voice/") or not 0 < n <= 32*MiB
                or z.getinfo(name).file_size != n):
            raise ValueError("voice size or path")
        data = z.read(name)
        if len(data) != n or hashlib.sha256(data).hexdigest() != att[key+"_sha256"]:
            raise ValueError("voice digest")
        return data

    original = read("original")
    return original, None if original.startswith(OPUS) else read("viewable")


def speech(path):
    proc = subprocess.run([str(SPEECH), str(path)], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}, check=True)
    return decode(proc.stdout)


def transcribe(audio, root, frame_samples, recognize):
    data, view = audio
    with tempfile.TemporaryDirectory(dir=root) as folder:
        wav = Path(folder)/"voice.wav"
        if data.startswith(OPUS):
            packed, samples = ogg(data, frame_samples)
            src = Path(folder)/"voice.ogg"
            src.write_bytes(packed)
            subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                            "-protocol_whitelist", "file", "-f", "ogg", "-i", str(src),
                            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                           timeout=20, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"})
            check_wav(wav.read_bytes(), samples)
        else:
            check_wav(view, silk_duration(data)*16)
            wav.write_bytes(view)
        result = recognize(wav)
        text = result.get("text")
        if (result.get("status") != "ok" or result.get("final") is not True or result.get("truncated")
                or result.get("ambiguous") or not isinstance(text, str) or not text.strip()
                or "\0" in text or len(text) > 4000):
            raise ValueError("unusable transcript")
        return text.strip()


def read_artifact(parent, item, dest=None):
    """Use the same no-follow FD for sizing, digest and copy. Never trust a path from agy."""
    name = item["name"]
    if (not re.fullmatch(r"[\w-][\w .-]{0,120}", name) or len(name.encode()) > 245
            or item["kind"] not in ("image","video","file","voice")):
        raise ValueError("invalid artifact")
    expected = private_dir(parent)
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if expected != (info.st_dev, info.st_ino):
            raise Unverified("artifact folder changed")
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    limit = {"image": 50*MiB, "voice": 524288}.get(item["kind"], 200*MiB)
    with os.fdopen(fd, "rb") as source:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or not 0 < st.st_size <= limit):
            raise ValueError("unsafe artifact")
        sha, count = hashlib.sha256(), 0
        voice = bytearray()
        for block in iter(lambda: source.read(MiB), b""):
            count += len(block)
            if count > st.st_size:
                raise ValueError("artifact grew")
            sha.update(block)
            if item["kind"] == "voice":
                voice.extend(block)
            if dest is not None:
                dest.write(block)
        if count != st.st_size or sha.hexdigest() != item["sha256"]:
            raise ValueError("changed artifact")
        if item["kind"] == "voice":
            if type(item["duration"]) is not int or not 1000 <= silk_duration(voice) == item["duration"] <= 60000:
                raise ValueError("bad voice duration")
        if item["kind"] == "video" and not (type(item["duration"]) is int and 1 <= item["duration"] <= 3600):
            raise ValueError("bad video duration")
        return count

class Media:
    def __init__(self, store, *, paired=False, native_voice=False, frame_samples=960,
                 recognize=speech):
        self.store = store
        self.paired, self.native_voice = paired, native_voice
        self.frame_samples, self.recognize = frame_samples, recognize
        self.artifacts = store.root/"artifacts"
        secure_root(self.artifacts)
        self.inbound = store.root/"inbound"
        secure_root(self.inbound)
        self.grants = {}

    async def image(self, bridge, source, folder):
        rev, client = bridge.revision, bridge.client

        def verified():
            return (bridge.authorized(rev) and bridge.allowed and not self.store.source()["paused"])

        async with bridge.read_lock:
            if not verified():
                raise Unverified("image blocked")
            second = source["create_s"]
            try:
                ext, data = await client.export(second, second, 512,
                                                voice=lambda z, rows: extract_image(z, rows, bridge.identity, source),
                                                download_missing=True)
            finally:
                bridge.cleanups.update(client.cleanup_failures)
        if not verified():
            raise Unverified("source changed")
        dest = Path(folder)/f"image.{ext}"
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return dest

    async def voice(self, bridge, source):
        rev, client = bridge.revision, bridge.client

        def verified():
            return (bridge.authorized(rev) and bridge.allowed and not self.store.source()["voice_fence"]
                    and not self.store.source()["paused"])

        async with bridge.read_lock:
            if not verified():
                raise Unverified("voice fenced")
            second = source["create_s"]
            try:
                audio = await client.export(second, second, 512, voice=lambda z, rows:
                                            extract_voice(z, rows, bridge.identity, source))
            finally:
                bridge.cleanups.update(client.cleanup_failures)
        if not verified():
            raise Unverified("source changed")
        text = await asyncio.to_thread(transcribe, audio, self.store.root, self.frame_samples, self.recognize)
        if not verified():
            raise Unverified("source changed")
        return text

    def directory(self, turn):
        if not re.fullmatch("[a-f0-9]{32}", turn):
            raise ValueError("invalid turn")
        folder = self.artifacts/turn
        secure_root(folder)
        return folder

    def authorize(self, turn, asset, kind, name, sha256, duration=None):
        """Host manifest only. The response can reference IDs, never create grants."""
        if (turn, asset) in self.grants or not re.fullmatch("[a-f0-9]{64}", sha256):
            raise ValueError("invalid grant")
        self.grants[turn, asset] = dict(kind=kind, name=name, sha256=sha256, duration=duration)

    def prepare(self, turn, output, service):
        text, items = output["text"], []
        upload = self.paired and service.upload is not None
        for art in output["artifacts"]:
            item = self.grants.get((turn, art["id"]))
            if not item or item["kind"] != art["kind"]:
                raise ValueError("unauthorized artifact")
            read_artifact(self.directory(turn), item)
            native = self.paired and self.native_voice and item["kind"] == "voice"
            if native or upload:
                items.append(dict(item, native=native))
            else:
                text += "\n当前通道未开放此附件，未投递。"
        if upload and len(text.encode()) > 12000:
            name = uuid.uuid4().hex+".md"
            fd = os.open(self.directory(turn)/name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode())
                f.flush()
                os.fsync(fd)
            items.insert(0, dict(kind="file", name=name, sha256=hashlib.sha256(text.encode()).hexdigest(),
                                 native=False, markdown=True))
            text = "结果较长，全文见 Markdown 附件。"
        if items:
            labels = {"image":"图片", "file":"文件", "video":"视频", "voice":"音频文件"}
            text += "\n随后发送" + "、".join("语音" if i["native"] else labels[i["kind"]] for i in items)+"。"
        return text, items

    def enqueue(self, task, turn, now, followup, prepared):
        text, items = prepared
        box = self.store.outbox
        if followup:
            text += "\n"+FOLLOWUP
        prev = box.queue("result/"+turn, text, now, "FOLLOWUP" if followup else "RESULT", task, turn)
        for idx, item in enumerate(items):
            if item["native"]:
                if not self.native_voice or not self.paired:
                    raise Unverified("native voice disabled")
                self.store.db.execute("UPDATE sources SET voice_fence=1 WHERE account_id=? AND chat_id=?",
                                      self.store.key)
            prev = box.queue(f"media/{turn}/{idx}", item, now, "MEDIA", task, turn, depends=prev)

    @staticmethod
    def stage(upload, batch, parent, item):
        private_dir(upload)
        folder = upload/batch
        folder.mkdir(mode=0o700)
        private_dir(folder)
        path = folder/item["name"]
        if path.parent != folder or Path(item["name"]).name != item["name"]:
            raise Unverified("unsafe filename")
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as dest:
            size = read_artifact(parent, item, dest)
            dest.flush()
            os.fsync(fd)
        return path, size

    def release(self, upload, batch, now, confirmed=False):
        row = self.store.db.execute("SELECT * FROM leases WHERE batch=? AND kind='upload'", (batch,)).fetchone()
        if not row or not confirmed or (row["state"] != "UNSENT" and row["not_before_ms"] > now):
            return False
        folder = upload/batch
        path = upload/row["relative_path"]
        if not re.fullmatch("[a-f0-9]{32}", batch) or path.parent != folder:
            raise Unverified("foreign lease")
        private_dir(upload)
        if os.path.lexists(folder):
            private_dir(folder)
            path.unlink(missing_ok=True)
            folder.rmdir()
        self.store.db.execute("DELETE FROM leases WHERE batch=?", (batch,))
        return True

    async def deliver(self, bridge, row, payload):
        client, rev = bridge.client, bridge.revision
        item = decode(payload)
        if (not self.paired or not row["depends_on"]
                or hashlib.sha256(payload).hexdigest() != row["payload_sha"]
                or not self.store.db.execute("""SELECT 1 FROM outbox WHERE out_id=? AND task_id=?
                       AND turn_id=? AND account_id=? AND chat_id=? AND state IN ('ACCEPTED','RECONCILED')
                       AND kind IN ('RESULT','FOLLOWUP','MEDIA')""",
                       (row["depends_on"], row["task_id"], row["turn_id"], *self.store.key)).fetchone()):
            raise Unverified("missing description")
        parent = self.directory(row["turn_id"])

        def recheck():
            bridge.reload_policy()
            if not bridge.allowed or not bridge.authorized(rev):
                raise Unverified("source changed")
            client.service.check_generation()

        if item["native"]:
            if not self.native_voice or item["kind"] != "voice" or not self.store.source()["voice_fence"]:
                raise Unverified("voice fence absent")
            buffer = io.BytesIO()
            size = await asyncio.to_thread(read_artifact, parent, item, buffer)
            recheck()
            await client.send_media(dict(voice_silk_base64=base64.b64encode(buffer.getvalue()).decode(),
                                         duration_ms=item["duration"]), size)
            return

        upload = client.service.upload
        if not upload:
            raise Unverified("media capability lost")
        batch = uuid.uuid4().hex
        name = item["name"]
        if Path(name).name != name or name in ("",".",".."):
            raise Unverified("unsafe filename")
        db = self.store.db
        db.execute("INSERT INTO leases VALUES(?,?,'upload',?,?,?,'STAGING')",
                   (batch,bridge.scheduler.epoch,batch+"/"+name,row["out_id"],millis()+600000))
        outcome = "UNSENT"
        try:
            copy = asyncio.create_task(asyncio.to_thread(self.stage, upload, batch, parent, item))
            try:
                path, size = await asyncio.shield(copy)
            except asyncio.CancelledError:
                await copy  # the staging thread must close its file before cleanup
                raise
            kind = "file" if item["kind"] == "voice" else item["kind"]
            body = dict(kind=kind, staged_path=str(path))
            if kind == "file":
                body["file_name"] = "[AG] "+("result.md" if item.get("markdown") else name)
            if kind == "video":
                body["duration_sec"] = item["duration"]
            recheck()
            outcome = "UNKNOWN"
            db.execute("UPDATE leases SET state='UNKNOWN' WHERE batch=?", (batch,))
            await client.send_media(body, size)
            outcome = "ACCEPTED"
        except IPCError as exc:
            if exc.status in (400,401,403,429,503):
                outcome = "UNSENT"
            raise
        finally:
            db.execute("UPDATE leases SET state=?,not_before_ms=? WHERE batch=?",
                       (outcome, millis()+600000, batch))
            if outcome == "UNSENT":
                self.release(upload, batch, millis(), confirmed=True)
