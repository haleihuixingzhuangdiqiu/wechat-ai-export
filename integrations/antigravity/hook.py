#!/usr/bin/python3 -B
"""Optional lifecycle observer. No registration, approval output or network contact."""
import json
import os
import select
import socket
import sys


def main():
    try:
        if not select.select([0],[],[],0.03)[0]:
            return
        os.set_blocking(0,False)
        data = os.read(0,4097)
        if len(data)>4096:
            return
        event = json.loads(data.decode()).get("hook_event_name")
        if event not in ("SessionStart","PreInvocation","Stop"):
            return
        # Host-created, connected datagram socket. No arbitrary paths or payloads.
        fd = int(os.environ.get("WX_OBSERVER_FD","-1"))
        if fd>=3:
            with socket.socket(fileno=fd) as sock:
                if sock.family==socket.AF_UNIX and sock.type==socket.SOCK_DGRAM:
                    sock.setblocking(False)
                    sock.send(json.dumps(dict(event=event)).encode())
    except (OSError,ValueError,TypeError,AttributeError,RecursionError):
        pass


if __name__=="__main__":
    main()
