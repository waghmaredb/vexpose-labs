# Idempotency gateway: retry-safe LLM calls

Companion code for **[The Idempotency Key: A Reference Architecture for Retry-Safe LLM Gateways](https://vexpose.blog/)** on vExpose.blog.

A model call is not idempotent: it spends tokens, and increasingly it takes actions. A gateway that treats a retry as a brand-new request bills you twice and lets an agent open the same incident twice. This gateway derives a stable key per request and makes a duplicate key cost nothing: no second bill, no second side effect.

| File | What it shows |
|------|---------------|
| [`gateway.py`](./gateway.py) | The four layers: fingerprint, dedup store with TTL, single-flight for in-flight duplicates, replay for completed ones. One `submit()` method. |
| [`demo.py`](./demo.py) | A deterministic retry-heavy workload driven through the gateway with real asyncio races, plus two correctness checks. |

## Run it

No dependencies. Python 3.9+.

```bash
python3 demo.py
```

```
logical requests               2,000
total submissions              3,600   (retries + concurrent dupes)
  coalesced in-flight          1,200   (Layer 3: joined a live call)
  replayed from cache            400   (Layer 4: served from store)

                               naive       gated
upstream model calls           3,600       2,000
tokens billed              5,400,000   3,000,000

duplicate calls suppressed: 44.4%  (1,600 of 3,600)
correctness: exactly 2,000 real calls for 2,000 logical requests (one each)

check: a failed call is never cached                      ok
check: the same key in two tenant scopes stays separate   ok
```

The workload is fixed, so this output is identical on every machine. The coalescing is not a formula: 1,200 pairs of submissions really do race, and the counters record what the gateway did.

> **What you can and cannot quote.** The 44.4% is a property of this demo's duplication mix (1,200 concurrent doubles and 400 late retries per 2,000 requests), and the token figures assume a stub that reports a fixed 1,500 tokens per call. Your saving depends on your own retry rate. The line that does not depend on the workload is the last one: exactly one upstream call per logical request.

## The rules the code enforces

- **Never cache a failure.** A failed call removes its key, so the first timeout does not poison every legitimate retry behind it. Waiters that had joined the failed call get the error too, not a silent empty response.
- **Scope the key.** `fingerprint()` folds a tenant, user or session scope into the key so one customer's key can never satisfy another's.
- **Prefer the client's `Idempotency-Key`.** Without one, the gateway hashes the normalized request, so semantically identical calls collide on purpose.

## Before production

- **Share the store.** The dict plus `asyncio.Lock` is correct for one process only. With more than one gateway replica, use a shared store and an atomic set-if-not-exists to claim a key.
- **Set the TTL to outlive the client's whole retry budget,** or a late retry passes an expired key and bills you anyway.
- **Give in-flight records a deadline.** Here an in-flight key lives until its call returns or raises. A real gateway needs an upstream timeout so a hung call cannot hold its waiters forever.
- **Decide what a replay is valid for.** A model answer, yes. A tool call whose downstream state has since changed, maybe not.
- **Streaming responses** need the stored response to be replayable as a stream. This reference handles whole responses only.
