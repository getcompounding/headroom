"""Stand-in for ``agy usage --json`` used by tests/test_antigravity.py; never the real CLI.

Usage: fake_agy.py <mode> [output-file] [pid-file] [count-file]

Each run appends a line to ``count-file`` (when given) so tests can count invocations.
"""

import subprocess
import sys
import time

mode = sys.argv[1]
output_file = sys.argv[2] if len(sys.argv) > 2 else ""
pid_file = sys.argv[3] if len(sys.argv) > 3 else ""
count_file = sys.argv[4] if len(sys.argv) > 4 else ""

if count_file:
    with open(count_file, "a") as f:
        f.write("run\n")


def spawn_grandchild(stdout=subprocess.DEVNULL):
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=stdout,
    )
    if pid_file:
        with open(pid_file, "w") as f:
            f.write(str(child.pid))


def emit_file():
    with open(output_file) as f:
        sys.stdout.write(f.read())
    sys.stdout.flush()


if mode == "hang":
    # Start a grandchild in the same group and never finish.
    spawn_grandchild()
    time.sleep(60)
elif mode == "output":
    emit_file()
elif mode == "exit":
    # Valid output, but a non-zero exit (e.g. not signed in) is still a failure.
    emit_file()
    sys.exit(2)
elif mode == "garbage":
    sys.stdout.write("this is not json\n")
elif mode == "linger":
    # Answer and exit, leaving a grandchild that still holds stdout open.
    emit_file()
    spawn_grandchild(stdout=None)
sys.exit(0)
