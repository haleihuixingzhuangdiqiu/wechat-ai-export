"""The directory, service identity, historical anchor and sender are separate checks."""
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

OWNER = os.environ.get("WXREMOTE_OWNER_ID", "wxid_example_owner")
ACCOUNT_DIR_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}_[0-9a-f]{4}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


class Unverified(ValueError):
    pass


def private_dir(path):
    path = Path(path)
    st = path.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or path.resolve(strict=True) != path or st.st_mode & 0o022):
        raise Unverified("untrusted directory")
    return st.st_dev, st.st_ino


def server_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"0|-?[1-9][0-9]{0,18}", value):
        raise ValueError("invalid server id")
    n = int(value)
    if not -(2**63) <= n < 2**63:
        raise ValueError("server id out of range")
    return value if n > 0 else None


def integer(value, bits=32, signed=False):
    low = -(2**(bits-1)) if signed else 0
    if type(value) is not int or not low <= value < (1 << (bits-int(signed))):
        raise ValueError("invalid wire integer")
    return value


def validate_record(m):
    if not isinstance(m, dict):
        raise ValueError("invalid message")
    server_id(m.get("svr_id"))
    integer(m.get("sort_seq"), 64, True)
    for key in ("local_id", "create_time", "type", "status", "sub_type", "real_sender_id"):
        integer(m.get(key))
    for key in ("sender_id", "sender_name", "text", "raw_content"):
        if not isinstance(m.get(key), str):
            raise ValueError("invalid message string")
        m[key].encode("utf-8")
    if type(m.get("is_self")) is not bool or not isinstance(m.get("attachments", []), list):
        raise ValueError("invalid message metadata")
    for a in m.get("attachments", []):
        if not isinstance(a, dict):
            raise ValueError("invalid attachment")
        if "svr_id" in a:
            integer(a["svr_id"], 64, True)


@dataclass(frozen=True)
class Identity:
    message_dir: Path
    anchor_svr: Optional[str]
    anchor_time: Optional[int]
    chat: str = OWNER
    account: str = OWNER
    supervised_v1: bool = False
    account_dir: Optional[str] = None

    def __post_init__(self):
        if (not OWNER_RE.fullmatch(self.account) or self.account == "filehelper"
                or self.chat not in (self.account, "filehelper")):
            raise Unverified("unsupported channel")
        parts = self.message_dir.parts
        expected_dir = self.account_dir
        if (len(parts) < 3 or parts[-2:] != ("db_storage", "message")
                or not ACCOUNT_DIR_RE.fullmatch(parts[-3])
                or not parts[-3].startswith(self.account + "_")
                or (expected_dir is not None and parts[-3] != expected_dir)):
            raise Unverified("unbound account root")

    @property
    def key(self):
        return self.account, self.chat

    def directory(self):
        return private_dir(self.message_dir)

    def sender(self, message):
        if message.get("sender_id") != self.account:
            return False
        if message.get("is_self") is True:
            return True
        # Live WeChat 4.2.1 self-chat: phone-sent messages sync with status=3, is_self=False.
        return self.chat == self.account and message.get("is_self") is False and message.get("status") == 3

    def conversation(self, reply, root):
        c = root.get("conversation")
        if (reply.get("chat_id") != self.chat or not isinstance(c, dict)
                or c.get("id") != self.chat or c.get("is_chatroom") is not False):
            raise Unverified("wrong conversation")

    async def verify(self, client, status):
        before = self.directory()
        if not self.anchor_svr or not server_id(self.anchor_svr) or not self.anchor_time:
            raise Unverified("account proof or anchor unavailable")
        account_id = status.get("account_id")
        if account_id:
            if account_id != self.account:
                raise Unverified("account mismatch")
        else:
            # Current v1 only echoes chat_id; default strict mode rejects missing account_id.
            # Supervised single-account mode requires explicit config + live ready/logged_in/guards + anchor match.
            ok_v1 = (self.supervised_v1 is True and status.get("logged_in") is True
                     and (status.get("supervised_v1") is True
                          or (status.get("ok") is True and status.get("ready") is True
                              and status.get("wechat_guards_ok") is True)))
            if not ok_v1:
                raise Unverified("account proof or anchor unavailable")
        rows = await client.export(self.anchor_time, self.anchor_time, 512)
        matches = [m for m in rows if m["svr_id"] == self.anchor_svr
                   and self.sender(m) and m["create_time"] == self.anchor_time]
        if len(matches) != 1 or before != self.directory():
            raise Unverified("anchor mismatch")
        return before
