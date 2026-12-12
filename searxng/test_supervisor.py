"""Process-group regression checks; no live providers or external services."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(os.environ.get("SEARXNG_RUNTIME_ROOT", Path(__file__).resolve().parents[1])) / "searxng"))
from run import stop


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def main():
    stubborn = "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); time.sleep(60)"
    for leader_exits in (True, False):
        script = (
            f"import subprocess, sys, time; child = subprocess.Popen([sys.executable, '-c', {stubborn!r}]); "
            + ("time.sleep(0.2)" if leader_exits else "time.sleep(60)")
        )
        leader = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, start_new_session=True)
        descendant = int(leader.stdout.readline())
        try:
            if leader_exits:
                assert leader.wait(timeout=3) == 0
            stop([leader])
            deadline = time.monotonic() + 2
            while alive(descendant) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not alive(descendant), "shutdown left stubborn descendant alive after leader exit"
        finally:
            try:
                os.killpg(leader.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            leader.wait(timeout=3)
            leader.stdout.close()
    child = subprocess.Popen([sys.executable, "-c", stubborn], stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert int(child.stdout.readline()) == child.pid
    started = time.monotonic()
    try:
        stop([child])
        assert child.returncode == -signal.SIGKILL
        assert 9 <= time.monotonic() - started < 15, "shutdown grace deadline not enforced"
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)
        child.stdout.close()
    print("supervisor: exited leaders, stubborn descendants and forced shutdown passed")


if __name__ == "__main__":
    main()
