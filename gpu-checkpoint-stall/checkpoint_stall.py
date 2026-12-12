"""
GPU idle at every save: time a stand-in training step against three save strategies.

Companion code for:
  https://vexpose.blog/2026/10/27/gpu-idle-at-every-save-nvme-checkpoint-stall/

A synchronous checkpoint puts three expensive things in the critical path: serialise
state, push it through the filesystem, fsync. The training step that triggered it
blocks until the bytes are durable, and the GPU waits on a disk.

This harness makes that visible with no GPU and no dependencies. It runs the same
loop three ways and reports, at per-step resolution, how much of the wall clock was
actually spent "training":

  sync           serialise + buffered write + fsync, inline on the training thread
  async          snapshot in memory on the training thread, background thread writes + fsyncs
  async-direct   same, but the writer uses O_DIRECT so the dump bypasses the page cache

    python3 checkpoint_stall.py --dir /mnt/ckpt --size-mb 2048

The "step" is a stand-in: it sleeps for --step-ms, the way a training thread waits on
a GPU kernel. That is the point. The step is identical in all three runs, so any gap
in utilization comes from the save path alone. Numbers are from YOUR disk; run it on
the filesystem you actually checkpoint to.
"""

import argparse
import mmap
import os
import queue
import threading
import time

CHUNK = 1 << 20   # 1 MiB writes, matching checkpoint_write.fio


def make_state(size_mb):
    """Stand-in for model + optimiser state: a page-aligned buffer of non-zero bytes.

    mmap gives page-aligned memory, which O_DIRECT requires. Filled with a repeating
    pseudo-random block so the device cannot cheat with zero-detection or dedupe.
    """
    size = size_mb * CHUNK
    state = mmap.mmap(-1, size)
    block = os.urandom(CHUNK)
    for off in range(0, size, CHUNK):
        state[off:off + CHUNK] = block
    return state


class SnapshotPool:
    """Two pre-allocated, pre-faulted, page-aligned host buffers, reused for every
    save: the stand-in for pinned host memory. Allocating a fresh buffer per save
    would put page faults on the training thread and hide the effect being measured.

    take() blocks when both buffers are still in flight. That back-pressure is
    deliberate: it surfaces 'checkpoint interval is shorter than checkpoint write
    time' instead of hiding it behind unbounded host memory.
    """

    def __init__(self, size, count=2):
        self.free = queue.Queue()
        for _ in range(count):
            buf = mmap.mmap(-1, size)
            buf.write(bytes(size))            # touch every page now, not during a step
            self.free.put(buf)

    def take(self, state):
        """Snapshot BEFORE enqueueing, so the next step cannot mutate weights
        mid-write. One memcpy: the only cost the step pays in the async strategies."""
        buf = self.free.get()
        dst, src = memoryview(buf), memoryview(state)
        dst[:] = src
        dst.release()
        src.release()
        return buf

    def give_back(self, buf):
        self.free.put(buf)


def write_checkpoint(buf, path, direct):
    """Write the whole buffer in 1 MiB chunks, then fsync. Returns True if O_DIRECT was used."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    used_direct = False
    fd = None
    if direct and hasattr(os, "O_DIRECT"):
        try:
            fd = os.open(path, flags | os.O_DIRECT, 0o644)
            used_direct = True
        except OSError:
            fd = None                      # filesystem refused O_DIRECT (tmpfs, some overlays)
    if fd is None:
        fd = os.open(path, flags, 0o644)
    try:
        view = memoryview(buf)
        for off in range(0, len(buf), CHUNK):
            os.write(fd, view[off:off + CHUNK])     # releases the GIL while in the kernel
        view.release()
        os.fsync(fd)
    finally:
        os.close(fd)
    return used_direct


class BackgroundWriter:
    """One writer thread: write + fsync happen here while the loop keeps stepping."""

    def __init__(self, path, direct, pool):
        self.path, self.direct, self.pool = path, direct, pool
        self.q = queue.Queue()
        self.used_direct = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while True:
            snap = self.q.get()
            if snap is None:
                return
            self.used_direct = write_checkpoint(snap, self.path, self.direct) or self.used_direct
            self.pool.give_back(snap)

    def enqueue(self, snap):
        self.q.put(snap)

    def drain(self):
        self.q.put(None)
        self.thread.join()


def run(strategy, state, path, steps, step_s, every):
    """Run the loop. Returns per-step wall times and whether O_DIRECT was really used."""
    writer = None
    used_direct = False
    if strategy != "sync":
        pool = SnapshotPool(len(state))
        writer = BackgroundWriter(path, direct=(strategy == "async-direct"), pool=pool)

    step_wall = []
    t_start = time.perf_counter()
    for i in range(1, steps + 1):
        t0 = time.perf_counter()
        time.sleep(step_s)                               # the stand-in training step
        if i % every == 0:
            if strategy == "sync":
                write_checkpoint(state, path, direct=False)   # the step waits for the disk
            else:
                writer.enqueue(pool.take(state))              # the step pays for one memcpy
        step_wall.append(time.perf_counter() - t0)
    loop_wall = time.perf_counter() - t_start

    if writer:
        writer.drain()                                   # durability of the last save
        used_direct = writer.used_direct
    total_wall = time.perf_counter() - t_start
    return step_wall, loop_wall, total_wall, used_direct


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", default=".", help="directory on the filesystem you checkpoint to")
    ap.add_argument("--size-mb", type=int, default=256, help="checkpoint size in MiB (default 256)")
    ap.add_argument("--steps", type=int, default=200, help="training steps to run (default 200)")
    ap.add_argument("--step-ms", type=float, default=20.0, help="stand-in step time (default 20)")
    ap.add_argument("--every", type=int, default=50, help="checkpoint every N steps (default 50)")
    args = ap.parse_args()

    path = os.path.join(args.dir, "checkpoint_stall.tmp")
    step_s = args.step_ms / 1000.0
    ideal = args.steps * step_s
    state = make_state(args.size_mb)

    print("checkpoint %d MiB every %d steps, %d steps of %.0f ms, writing to %s" % (
        args.size_mb, args.every, args.steps, args.step_ms, os.path.abspath(args.dir)))
    print()
    print("%-13s %10s %12s %14s %15s" % (
        "strategy", "loop (s)", "utilization", "worst step", "slowdown vs ideal"))

    notes = []
    try:
        for strategy in ("sync", "async", "async-direct"):
            step_wall, loop_wall, total_wall, used_direct = run(
                strategy, state, path, args.steps, step_s, args.every)
            util = 100.0 * ideal / loop_wall
            print("%-13s %10.2f %11.1f%% %11.0f ms %14.2fx" % (
                strategy, loop_wall, util, max(step_wall) * 1000.0, loop_wall / ideal))
            if strategy == "async-direct" and not used_direct:
                notes.append("O_DIRECT was not available on this filesystem/OS, so "
                             "'async-direct' fell back to buffered writes.")
            if strategy != "sync" and total_wall - loop_wall > 0.05:
                notes.append("%s: last save finished %.2f s after the loop ended." % (
                    strategy, total_wall - loop_wall))
    finally:
        if os.path.exists(path):
            os.unlink(path)

    print()
    print("utilization = time the step was 'training' / loop wall clock.")
    print("worst step  = the cliff an averaged dashboard hides.")
    for note in notes:
        print("note: " + note)


if __name__ == "__main__":
    main()
