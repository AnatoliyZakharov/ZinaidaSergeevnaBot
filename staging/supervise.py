"""Run a command with a time limit and leave none of its processes behind.

A browser starts its helpers in groups of their own, so the whole process tree is collected.
"""
import os
import signal
import subprocess
import time

TIMED_OUT = 124


def snapshot():
    """Running processes: id -> (parent, start time). The start time tells a process from a later one with its id."""
    rows = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,lstart="], check=True, stdout=subprocess.PIPE,
                          text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    return {int(pid): (int(parent), start.strip())
            for pid, parent, state, start in (row.split(None, 3) for row in rows.splitlines())
            if not state.startswith("Z")}


def extend(known, running):
    """Add descendants of known processes. An id that belongs to another process by now is never followed."""
    children = {}
    for pid, (parent, _) in running.items():
        children.setdefault(parent, []).append(pid)
    queue = [pid for pid, start in known.items() if pid in running and running[pid][1] == start]
    while queue:
        for pid in children.get(queue.pop(), []):
            if pid not in known:
                known[pid] = running[pid][1]
                queue.append(pid)


def alive(known, running):
    return [pid for pid, start in known.items() if pid in running and running[pid][1] == start]


def send(known, number):
    for pid in alive(known, snapshot()):
        # Linux: the descriptor stays with this process, so its id cannot change hands after the check.
        handle = None
        try:
            if hasattr(os, "pidfd_open"):
                handle = os.pidfd_open(pid)
            if pid not in alive({pid: known[pid]}, snapshot()):
                continue
            if handle is None:
                os.kill(pid, number)
            else:
                signal.pidfd_send_signal(handle, number)
        except (ProcessLookupError, PermissionError):  # ended, or not ours: go on with the others
            pass
        finally:
            if handle is not None:
                os.close(handle)


def stop_tree(child, grace=5):
    running = snapshot()
    known = {child.pid: running[child.pid][1]} if child.pid in running else {}
    extend(known, running)
    send(known, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        child.poll()
        running = snapshot()
        extend(known, running)  # helpers started meanwhile
        if not alive(known, running):
            break
        time.sleep(0.1)
    send(known, signal.SIGKILL)
    child.wait()


def run(command, limit, **options):
    """The exit code of the command, or TIMED_OUT. Interrupting this process also stops the tree."""
    def interrupt(number, _frame):
        raise SystemExit(128 + number)

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGHUP)}
    child = subprocess.Popen(command, **options)
    try:
        return child.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        print(f"FAIL: no result in {limit} s, stopping", flush=True)
        return TIMED_OUT
    finally:
        if child.poll() is None:
            stop_tree(child)
        for number, handler in previous.items():
            signal.signal(number, handler)
