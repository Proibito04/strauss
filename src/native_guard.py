"""Own a managed CLI's process group until it exits or its supervisor disappears."""
import json
import os
import select
import signal
import subprocess
import sys
import time


def main():
    if os.getpgrp() != os.getpid():
        raise SystemExit("The native guard requires its own process group")
    lease = int(sys.argv[1])
    os.fstat(lease)
    # The supervisor writes one command and keeps the pipe open. The CLI has
    # disconnected stdin and cannot inherit the write end of that lifeline.
    command = json.loads(sys.stdin.buffer.readline())
    # A callable handler is reset to default on exec in the child. Keep the
    # guard alive through TERM so a surviving helper cannot outlive the lease.
    signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, pass_fds=(lease,))
    except OSError as exc:
        print(f"Unable to start the configured worker: {exc.strerror}", file=sys.stderr)
        return 127
    while True:
        if select.select([sys.stdin], [], [], 0.1)[0]:
            # Only the supervisor owns the writer. EOF proves it has gone away.
            if not os.read(sys.stdin.fileno(), 1):
                os.killpg(0, signal.SIGTERM)
                time.sleep(1)
                os.killpg(0, signal.SIGKILL)
        code = child.poll()
        if code is not None:
            return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
