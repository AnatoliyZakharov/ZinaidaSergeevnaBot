"""Run a command with a time limit and leave none of its processes behind.

A browser starts its helpers in groups of their own, so the whole process tree is collected.
"""
import os
import signal
import subprocess
import time

TIMED_OUT = 124


def tree(root):
    """Process ids of root and everything started from it, with their start times."""
    rows = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart="], check=True, stdout=subprocess.PIPE, text=True).stdout
    children, started = {}, {}
    for row in rows.splitlines():
        pid, parent, start = row.split(None, 2)
        children.setdefault(int(parent), []).append(int(pid))
        started[int(pid)] = start.strip()
    found, queue = {}, [root]
    while queue:
        pid = queue.pop()
        if pid in started and pid not in found:
            found[pid] = started[pid]
            queue += children.get(pid, [])
    return found


def alive(processes):
    """The start time tells our process from a new one that got the same id."""
    rows = subprocess.run(["ps", "-axo", "pid=,stat=,lstart="], check=True, stdout=subprocess.PIPE, text=True).stdout
    now = {int(pid): (state, start.strip()) for pid, state, start in
           (row.split(None, 2) for row in rows.splitlines())}
    return [pid for pid, start in processes.items()
            if pid in now and now[pid][1] == start and not now[pid][0].startswith("Z")]


def send(processes, number):
    for pid in alive(processes):
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass


def stop_tree(child, grace=5):
    processes = tree(child.pid)
    send(processes, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        child.poll()
        for pid in list(processes):  # helpers started meanwhile
            processes.update(tree(pid))
        if not alive(processes):
            break
        time.sleep(0.1)
    send(processes, signal.SIGKILL)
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
