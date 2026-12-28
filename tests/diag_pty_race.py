import errno, os, pty, select, subprocess, sys, time


def once(keep_slave, delay):
    master, slave = pty.openpty()
    p = subprocess.Popen(["/bin/echo", "WORKER_AGENTS_INVALID"], stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    if not keep_slave:
        os.close(slave)
    time.sleep(delay)          # a loaded machine: the child is gone before the first read
    out, end = b"", time.monotonic() + 5
    while time.monotonic() < end:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                c = os.read(master, 65536)
            except OSError as e:
                if e.errno == errno.EIO:
                    break
                raise
            if not c:
                break
            out += c
        if p.poll() is not None and not ready:
            break
    p.wait(timeout=5)
    if keep_slave:
        os.close(slave)
    os.close(master)
    return b"WORKER_AGENTS_INVALID" in out


for keep in (False, True):
    for delay in (0, 0.2):
        n = 100
        print("slave kept open" if keep else "as now", f"delay {delay} s:", sum(once(keep, delay) for _ in range(n)), "of", n, "kept their output", flush=True)
