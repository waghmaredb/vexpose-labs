# GPU checkpoint stall: measure the save path, not the spec sheet

Companion code for **[GPU Idle at Every Save: The NVMe Checkpoint Stall](https://vexpose.blog/2026/10/27/gpu-idle-at-every-save-nvme-checkpoint-stall/)** on vExpose.blog.

A synchronous checkpoint serialises state, pushes it through the filesystem and calls `fsync`, all on the thread that drives the GPU. The step that triggered the save blocks until the bytes are durable. A one-minute utilization average cannot show a multi-second stall, so the dashboard says "healthy" while the most expensive silicon in the building waits on a disk.

| File | What it shows |
|------|---------------|
| [`checkpoint_write.fio`](./checkpoint_write.fio) | An `fio` job that models a real checkpoint: sequential, 1 MiB blocks, `O_DIRECT`, `fsync` per write. First one rank alone, then every rank at once. |
| [`checkpoint_stall.py`](./checkpoint_stall.py) | A dependency-free harness that times a stand-in training step against three save strategies and prints the utilization gap at per-step resolution. |

## 1. Benchmark the pattern your checkpoint actually produces

```bash
CKPT_DIR=/mnt/ckpt CKPT_SIZE=20G RANKS=8 fio checkpoint_write.fio
```

Point `CKPT_DIR` at the filesystem your runs checkpoint to. The job writes `CKPT_SIZE` once, then `RANKS × CKPT_SIZE`, and deletes both, so check free space first.

- **Write bandwidth, one rank:** `CKPT_SIZE ÷ bandwidth` is how many seconds a synchronous save holds the GPU.
- **Sync latency p99:** the `fsync` tail. That is the cliff in the utilization graph.
- **All ranks vs one rank:** how far the device degrades when every rank saves at the same step boundary.

## 2. See what it does to the training loop

No GPU and no dependencies needed. Python 3.9+ on Linux.

```bash
python3 checkpoint_stall.py --dir /mnt/ckpt --size-mb 2048
```

The harness runs the same loop three ways:

| Strategy | What the training thread pays for |
|----------|-----------------------------------|
| `sync` | Buffered write + `fsync`, inline. The step waits for the disk. |
| `async` | One `memcpy` into a pre-allocated host buffer. A background thread writes and `fsync`s. |
| `async-direct` | Same, and the writer uses `O_DIRECT` so the dump bypasses the page cache instead of evicting the data your loader is about to read. |

Example output:

```
checkpoint 256 MiB every 50 steps, 200 steps of 20 ms, writing to <dir>

strategy        loop (s)  utilization     worst step slowdown vs ideal
sync                4.80        83.4%         228 ms           1.20x
async               4.14        96.6%          48 ms           1.04x
async-direct        4.18        95.8%          63 ms           1.04x
```

> **This is an example of the output format, not a benchmark.** It came from one run on a 2-vCPU cloud sandbox with a virtualised disk and a 256 MiB stand-in checkpoint. Do not quote these figures. Real checkpoints are tens of gigabytes on real NVMe; the gap on your hardware is the only number that matters, and this prints it.

## How to read your own run

- **`worst step`** is the stall an averaged dashboard hides. In `sync` it is one full write plus `fsync`.
- **`utilization`** is the share of the loop's wall clock the stand-in step was actually "training". The step is a fixed sleep, identical in all three runs, so any gap comes from the save path alone.
- **If `async` does not beat `sync` on your machine,** that is a finding, not a bug: your storage is absorbing that checkpoint size faster than a host memory copy. Raise `--size-mb` toward your real checkpoint size before concluding anything.
- **`async-direct` vs `async`** will look similar here, because this harness has no data loader competing for the page cache. `O_DIRECT` earns its place in a real run by not evicting the loader's data.

## What the harness does not model

- Serialisation cost (`torch.save` pickling). The state here is a raw byte buffer.
- Real pinned (page-locked) memory. Two pre-faulted, reused host buffers stand in for it.
- A data loader fighting for the page cache, which is where buffered checkpoint writes hurt most.
- Multiple ranks. Use the `fio` job for that.

The correctness rule from the post is enforced in code: **snapshot before you enqueue**, so the next step cannot mutate weights mid-write. The snapshot pool is bounded at two buffers, so if a save is still in flight when the next two arrive, the loop blocks rather than silently consuming unbounded host memory.

Clean up: the harness deletes `checkpoint_stall.tmp` when it finishes or fails.
