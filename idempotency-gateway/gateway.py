"""
A retry-safe LLM gateway: duplicate submissions collapse to exactly one upstream call.

Companion code for:
  https://vexpose.blog/  (The Idempotency Key: A Reference Architecture for Retry-Safe LLM Gateways)

A model call is not idempotent: it spends tokens, and increasingly it takes actions.
A gateway that treats a retry as a brand-new request bills you twice and lets an agent
open the same ticket twice. This is the idempotency discipline databases have leaned
on for decades, moved up to the gateway. Four plain layers:

  1. Fingerprint    a stable key: the client's Idempotency-Key, else a hash of the
                    normalized request
  2. Dedup store    key -> {state, response, expires_at}, with a TTL
  3. Single-flight  duplicates of an in-flight key await the one upstream call
  4. Replay         a completed key inside its TTL returns the stored response

The store here is a dict guarded by an asyncio lock, which is correct for ONE process.
In production the store is shared (Redis or similar) and the "do I own this key?" step
is an atomic SET-if-not-exists, so that two gateway replicas cannot both claim a key.

Run the workload demo:

    python3 demo.py
"""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Optional


def fingerprint(request, idempotency_key=None, scope=""):
    """Layer 1: a stable key for a request.

    Prefer the client-supplied Idempotency-Key. Without one, hash the normalized
    request (sorted keys, no insignificant whitespace) so that semantically identical
    calls collide on purpose.

    `scope` is the tenant / user / session the key is valid within. It is folded
    into the key so that one customer's key can never satisfy another's.
    """
    if idempotency_key:
        material = "key:" + idempotency_key
    else:
        material = "req:" + json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((scope + "\x1f" + material).encode()).hexdigest()


@dataclass
class _Record:
    state: str                                  # "inflight" | "done"
    event: asyncio.Event
    response: Any = None
    error: Optional[BaseException] = None
    expires_at: float = float("inf")


@dataclass
class Stats:
    submissions: int = 0
    upstream_calls: int = 0
    coalesced: int = 0                          # Layer 3: joined a live call
    replayed: int = 0                           # Layer 4: served from the store


class IdempotencyGateway:
    def __init__(self, upstream, ttl_seconds=300.0):
        """`upstream` is an async callable(request) -> response: the real model call.

        Set the TTL to outlive the client's ENTIRE retry budget. A late retry that
        arrives after the key expired sails straight past it and bills you anyway.
        """
        self._upstream = upstream
        self._ttl = ttl_seconds
        self._store = {}                        # Layer 2: the dedup store
        self._lock = asyncio.Lock()
        self.stats = Stats()

    def _live(self, key, now):
        """Return the record for `key` unless it is a completed record past its TTL."""
        rec = self._store.get(key)
        if rec and rec.state == "done" and rec.expires_at <= now:
            del self._store[key]
            return None
        return rec

    async def submit(self, request, idempotency_key=None, scope=""):
        self.stats.submissions += 1
        key = fingerprint(request, idempotency_key, scope)     # 1. stable key
        async with self._lock:                                 # Redis SETNX in prod
            rec = self._live(key, time.monotonic())
            if rec and rec.state == "done":
                self.stats.replayed += 1
                return rec.response                            # 4. replay, no upstream call
            if rec:                                            # 3. a call is already in flight
                self.stats.coalesced += 1
                waiter = rec
            else:                                              # we own this key
                waiter = None
                rec = _Record(state="inflight", event=asyncio.Event())
                self._store[key] = rec

        if waiter:                                             # coalesced: share the one result
            await waiter.event.wait()
            if waiter.error is not None:                       # the one call failed: say so,
                raise waiter.error                             # do not hand back a silent None
            return waiter.response

        try:                                                   # the single real call
            self.stats.upstream_calls += 1
            rec.response = await self._upstream(request)
            rec.state, rec.expires_at = "done", time.monotonic() + self._ttl
            return rec.response
        except Exception as exc:
            rec.error = exc
            self._store.pop(key, None)                         # never cache a failure
            raise
        finally:
            rec.event.set()
