"""Child process that sees the engine's Python threads stop, including while the GIL is held.

Started by ``stall_watcher.StallWatcher`` as a plain script with ``-I -S``, so it
imports only the standard library, shares no lock with the engine and needs none
of its code to run. It reads the time of the last heartbeat from shared memory.
When that time is older than the limit it appends one record to the dated fault
evidence file and prints one line on stderr. A second line is printed when the
heartbeat returns. It never signals, stops or restarts the engine.

Shared memory holds four signed 64-bit words: the heartbeat (CLOCK_MONOTONIC ns,
0 while disarmed), the number of stalls seen, the CLOCK_MONOTONIC_RAW time at
which the newest one was reported, and the pid of a child that is ready.

Time during which this process did not run itself does not count towards a
stall, so a suspended host or container is not reported.
"""

import contextlib
import datetime
import json
import mmap
import os
import signal
import sys
import time

WORDS = 4
BEAT, STALLS, REPORTED_AT, READY = range(WORDS)
POLL_S = 0.005
MAX_COUNTED_GAP_NS = 20_000_000
TAIPEI = datetime.timezone(datetime.timedelta(hours=8))


def say(text):
    """Print on stderr; a closed stderr must not end the watcher."""
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(text)
        sys.stderr.flush()


def report(directory, max_bytes, parent, subject, stale_ns):
    """Write the evidence line, then the stderr line; a storage failure does not lose the second."""
    record = {
        "wall_ns": time.time_ns(),
        "fault": "event_loop_stall",
        "subject": subject,
        "bound_ms": round(stale_ns / 1e6, 3),
        "pid": parent,
        "watcher_pid": os.getpid(),
    }
    line = json.dumps(record) + "\n"
    if directory:
        try:
            os.makedirs(directory, exist_ok=True)
            name = datetime.datetime.now(tz=TAIPEI).strftime("%Y%m%d") + ".jsonl"
            path = os.path.join(directory, name)
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if size + len(line) > max_bytes:
                raise OSError("fault evidence file is full")
            with open(path, "ab", buffering=0) as stream:
                stream.write(line.encode())
        except OSError as error:
            line = json.dumps(record | {"evidence_error": str(error)}) + "\n"
    say("critical_fault_detected " + line)


def watch(words, parent, stall_ns, directory, max_bytes):
    """Poll until the engine process is gone."""
    clock = time.monotonic_ns
    seen, watched_ns, reported = 0, 0, False
    previous = clock()
    words[READY] = os.getpid()
    while True:
        time.sleep(POLL_S)
        now = clock()
        gap, previous = now - previous, now
        beat = words[BEAT]
        if os.getppid() != parent:
            if beat:
                report(directory, max_bytes, parent, "engine_process_gone", now - beat)
            return
        if beat != seen:
            if reported and beat:
                say(f"critical_fault_cleared fault=event_loop_stall lasted_ms={(beat - seen) / 1e6:.1f}\n")
            seen, watched_ns, reported = beat, 0, False
            continue
        watched_ns += min(gap, MAX_COUNTED_GAP_NS)
        if beat and not reported and now - beat >= stall_ns and watched_ns >= stall_ns - 2 * MAX_COUNTED_GAP_NS:
            reported = True
            report(directory, max_bytes, parent, "python_threads_stopped", now - beat)
            words[REPORTED_AT] = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            words[STALLS] += 1


def main(arguments):
    descriptor, parent, stall_ns, max_bytes = (int(value) for value in arguments[:4])
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with mmap.mmap(descriptor, WORDS * 8) as shared:
        watch(memoryview(shared).cast("q"), parent, stall_ns, arguments[4], max_bytes)


if __name__ == "__main__":
    main(sys.argv[1:])
