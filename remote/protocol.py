"""Whole-message grammar and the only text envelope used by the sender."""
import re
import secrets
import unicodedata
from typing import NamedTuple

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE = "[" + ALPHABET + "]{6}"
MARKER = re.compile(r"· (r[" + ALPHABET + r"]{7})\s*\Z")
PREFIXES = ("[AG]", "【AG】", "[AI]", "【AI】")
FOLLOWUP = "60 秒内可直接补充"


class Action(NamedTuple):
    kind: str
    target: str = ""
    body: str = ""


def code(prefix, size=6):
    return prefix + "".join(secrets.choice(ALPHABET) for _ in range(size))


def reserved(text):
    for i, char in enumerate(text):
        if not char.isspace() and unicodedata.category(char) != "Cf":
            return text.startswith(PREFIXES, i)
    return False


def parse(message, voice_fence=False):
    text, raw = message["text"], message["raw_content"]
    if reserved(text) or reserved(raw):
        return Action("echo")
    if message["type"] == 34 and not voice_fence and "quote" not in message:
        return Action("voice")
    if message["type"] == 3 and "quote" not in message:
        return Action("image")
    if (message["type"] != 1 or "quote" in message or "attachments" in message
            or text != raw or not text.strip()
            or any(c not in "\n\r\t" and unicodedata.category(c) in ("Cc", "Cf") for c in text)):
        return Action("reject")
    text = text.strip()
    if text in ("/status", "/tasks", "/help", "/pause", "/resume"):
        return Action(text[1:])
    m = re.fullmatch(r"/cancel(?:[ \t]+#?(T" + CODE + r"))?", text)
    if m:
        return Action("cancel", m[1] or "")
    m = re.fullmatch(r"/away(?:[ \t]+(off|[1-9][0-9]{0,3}[mh]))?", text)
    if m:
        value = m[1] or "2h"
        seconds = 0 if value == "off" else int(value[:-1]) * (60 if value[-1] == "m" else 3600)
        return Action("away", body=str(seconds)) if seconds <= 86400 else Action("invalid")
    m = re.fullmatch(r"#(A" + CODE + r")[ \t]+([0-9]+(?:,[0-9]+)*)", text)
    if m:
        return Action("decision", m[1], m[2])
    m = re.fullmatch(r"#(T" + CODE + r")[ \t]+(\S.*)", text, re.S)
    if m:
        return Action("continue", m[1], m[2])
    if text.startswith(("/", "#")) or re.fullmatch("[0-9]+(?:,[0-9]+)*", text):
        return Action("invalid")
    return Action("new", body=text)


def verify_envelope(text, marker):
    encoded = text.encode("utf-8")
    match = MARKER.search(text)
    if (not encoded.startswith(b"[AG] ") or len(encoded) > 4000 or b"\0" in encoded
            or not match or match[1] != marker):
        raise ValueError("invalid outbound envelope")
    return encoded


def envelope(body, task_id=None):
    if not body.strip() or "\0" in body:
        raise ValueError("invalid text")
    prefix = "[AG] " + (task_id + " " if task_id else "")
    # Reserve space for both the sequence number and the per-part receipt key.
    budget = 4000 - len(prefix.encode()) - 48
    if budget < 4:
        raise ValueError("invalid task id")
    chunks = []
    start = used = 0
    for i, c in enumerate(body):
        size = len(c.encode())
        if used + size > budget:
            chunks.append(body[start:i])
            start, used = i, 0
        used += size
    chunks.append(body[start:])
    for index, chunk in enumerate(chunks, 1):
        marker = code("r", 7)
        part = f"({index}/{len(chunks)}) " if len(chunks) > 1 else ""
        text = f"{prefix}{part}{chunk} · {marker}"
        yield index, marker, verify_envelope(text, marker)
