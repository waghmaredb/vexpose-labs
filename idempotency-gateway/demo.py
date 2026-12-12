"""
Workload demo: drive a retry-heavy workload through the gateway and count what
actually reaches the model.

Companion code for:
  https://vexpose.blog/  (The Idempotency Key: A Reference Architecture for Retry-Safe LLM Gateways)

    python3 demo.py

The workload is fixed and deterministic, so the output is the same on every machine:

  * 2,000 logical requests
  * 1,200 of them are double-submitted concurrently (the double-click, or the retry
    that fires before the first response lands)
  *   400 of them are retried after the first response already completed (the client
    timed out, the model finished anyway)

The single-flight behaviour is real asyncio, not a formula: the duplicates genuinely
race, and the counts below are what the gateway did. The upstream "model" is a stub
that sleeps briefly and reports a fixed token count. The duplication mix is this
demo's, not yours: measure your own retry rate before quoting a saving.
"""

import asyncio
from collections import Counter

from gateway import IdempotencyGateway

LOGICAL = 2000
CONCURRENT_DUPES = 1200          # requests 0..1199 are submitted twice at once
LATE_RETRIES = 400               # requests 1600..1999 are retried after completion
TOKENS_PER_CALL = 1500           # fixed, so the arithmetic is easy to check by hand


async def run_workload():
    calls_per_request = Counter()

    async def upstream(request):
        """Stub model: takes a moment (the in-flight window), then answers."""
        calls_per_request[request["id"]] += 1
        await asyncio.sleep(0.001)
        return {"id": request["id"], "answer": "ok", "tokens": TOKENS_PER_CALL}

    gw = IdempotencyGateway(upstream, ttl_seconds=300)

    async def client(i):
        request = {"id": i, "model": "stub", "messages": [{"role": "user", "content": "task %d" % i}]}
        key = "req-%d" % i
        if i < CONCURRENT_DUPES:                               # concurrent double-submit
            first, second = await asyncio.gather(gw.submit(request, key), gw.submit(request, key))
            assert first is second, "both submissions must share the one response"
        else:
            await gw.submit(request, key)
        if i >= LOGICAL - LATE_RETRIES:                        # retry after completion
            await gw.submit(request, key)

    await asyncio.gather(*(client(i) for i in range(LOGICAL)))
    return gw.stats, calls_per_request


async def failure_is_not_cached():
    """A failed call must leave the key free, or the first timeout poisons every
    legitimate retry behind it."""
    attempts = []

    async def flaky(request):
        attempts.append(1)
        if len(attempts) == 1:
            raise TimeoutError("upstream timed out")
        return {"answer": "ok"}

    gw = IdempotencyGateway(flaky)
    try:
        await gw.submit({"q": "x"}, "k1")
    except TimeoutError:
        pass
    response = await gw.submit({"q": "x"}, "k1")               # the retry must reach upstream
    return len(attempts) == 2 and response == {"answer": "ok"} and gw.stats.replayed == 0


async def scope_isolates_tenants():
    """The same key from two tenants must never share a response."""
    async def upstream(request):
        return {"for": request["tenant"]}

    gw = IdempotencyGateway(upstream)
    a = await gw.submit({"tenant": "a"}, "same-key", scope="tenant-a")
    b = await gw.submit({"tenant": "b"}, "same-key", scope="tenant-b")
    return a == {"for": "a"} and b == {"for": "b"} and gw.stats.upstream_calls == 2


def main():
    stats, calls = asyncio.run(run_workload())

    naive_calls = stats.submissions                            # no gateway: every submission is a call
    gated_calls = stats.upstream_calls
    suppressed = naive_calls - gated_calls
    exactly_once = len(calls) == LOGICAL and all(n == 1 for n in calls.values())

    print("logical requests           %9s" % format(LOGICAL, ","))
    print("total submissions          %9s   (retries + concurrent dupes)" % format(stats.submissions, ","))
    print("  coalesced in-flight      %9s   (Layer 3: joined a live call)" % format(stats.coalesced, ","))
    print("  replayed from cache      %9s   (Layer 4: served from store)" % format(stats.replayed, ","))
    print()
    print("%-22s %13s %11s" % ("", "naive", "gated"))
    print("%-22s %13s %11s" % ("upstream model calls", format(naive_calls, ","), format(gated_calls, ",")))
    print("%-22s %13s %11s" % ("tokens billed", format(naive_calls * TOKENS_PER_CALL, ","),
                               format(gated_calls * TOKENS_PER_CALL, ",")))
    print()
    print("duplicate calls suppressed: %.1f%%  (%s of %s)" % (
        100.0 * suppressed / naive_calls, format(suppressed, ","), format(naive_calls, ",")))
    print("correctness: %s" % (
        "exactly %s real calls for %s logical requests (one each)" % (
            format(gated_calls, ","), format(LOGICAL, ","))
        if exactly_once else "FAILED: some request reached the model more or less than once"))

    checks = [
        ("a failed call is never cached", asyncio.run(failure_is_not_cached())),
        ("the same key in two tenant scopes stays separate", asyncio.run(scope_isolates_tenants())),
    ]
    print()
    for name, ok in checks:
        print("check: %-50s %s" % (name, "ok" if ok else "FAILED"))

    print()
    print("Tokens are a fixed %s per call in this stub, and the duplication mix is the demo's." % (
        format(TOKENS_PER_CALL, ",")))
    print("The percentage is a property of this workload. The line that does not move is correctness.")

    if not exactly_once or not all(ok for _, ok in checks):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
