"""Stand-in for ``codex app-server`` used by tests/test_codex.py; never the real CLI.

Usage: fake_codex.py <mode> [reply-file] [pid-file]
"""

import json
import os
import subprocess
import sys
import time

mode = sys.argv[1]
reply_file = sys.argv[2] if len(sys.argv) > 2 else ""
pid_file = sys.argv[3] if len(sys.argv) > 3 else ""


def send(message):
    sys.stdout.write((message if isinstance(message, str) else json.dumps(message)) + "\n")
    sys.stdout.flush()


def spawn_grandchild():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    if pid_file:
        with open(pid_file, "w") as f:
            f.write(str(child.pid))


if mode == "hang":
    # Ignore stdin entirely, start a grandchild in the same group, never answer.
    spawn_grandchild()
    time.sleep(60)
    sys.exit(0)

for raw in sys.stdin:
    request = json.loads(raw)
    request_id = request.get("id")
    if mode == "exit":
        sys.exit(3)
    # After these, keep reading stdin so the stub exits when the adapter closes it.
    if mode == "close-stdout" and request_id == 1:
        os.close(1)
    if mode == "close-stdout":
        continue
    if mode == "garbage":
        if request_id == 1:
            send("this is not json")
        continue
    if request_id == 1:
        if mode == "error1":
            send({"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "x"}})
            continue
        send({"jsonrpc": "2.0", "id": 1, "result": {}})
        send({"jsonrpc": "2.0", "method": "some/notification", "params": {}})
        send({"jsonrpc": "2.0", "id": 99, "result": {}})
        send(["not", "an", "object"])
        send("")
    elif request_id == 2:
        if mode == "error2":
            send({"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "x"}})
        else:
            with open(reply_file) as f:
                send(json.dumps(json.load(f)))
        if mode == "linger":
            # Answer, then ignore stdin closing and keep a grandchild running.
            spawn_grandchild()
            time.sleep(60)
sys.exit(0)
