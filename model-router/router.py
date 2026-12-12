"""
The model router: a deterministic policy gate in front of the model fleet.

Companion code for:
  https://vexpose.blog/  (The Model Router: A Reference Architecture for Cost-Aware LLM Routing)

For each request the gate:
  1. classifies the task (a cheap, deterministic guess; it does not have to be right),
  2. starts at the cheapest tier willing to attempt that task class,
  3. checks the estimated cost against the tenant's remaining budget BEFORE the call,
  4. verifies the answer against a task-specific quality floor,
  5. returns on a pass, or escalates one rung up the ladder on a miss.

Every decision is appended to an audit trail, so you can read after the fact exactly
why a request landed where it did.

Runs offline against a fake fleet. No API keys, no network, no dependencies:

    python3 router.py

The prices below are PLACEHOLDERS on purpose. They are relative units, not any
provider's list price. Put your providers' current prices in and the routing logic
is unchanged.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from eval_quality import build_floors, quality_floor

# --------------------------------------------------------------------------- config

# PLACEHOLDER prices, in arbitrary units per million tokens. Replace with real ones.
LADDER_CONFIG = [
    {"name": "small",    "price_in": 1.0,  "price_out": 2.0},
    {"name": "mid",      "price_in": 5.0,  "price_out": 10.0},
    {"name": "frontier", "price_in": 25.0, "price_out": 50.0},
]

# Which rung each task class STARTS on. A lookup table you can read in ten seconds.
# It only has to be a reasonable starting point: if it starts too low, the floor
# rejects the answer and the gate escalates. One extra hop, not a wrong answer shipped.
START_RUNG = {
    "classify": 0,
    "extract": 0,
    "rag": 0,
    "summarise": 0,
    "code": 1,
}

# Expected output size per task class, used for the pre-call cost estimate.
EST_OUTPUT_TOKENS = {"classify": 8, "extract": 120, "rag": 250, "summarise": 200, "code": 400}

# Per-tenant budget caps, in the same placeholder units as the prices.
TENANT_BUDGETS = {"claims-team": 0.0500, "intern-sandbox": 0.0006}


# --------------------------------------------------------------------------- pieces

def tokens(text):
    """Rough token estimate (about 4 characters per token). Swap in a real tokenizer."""
    return max(1, len(text) // 4)


@dataclass
class Tier:
    name: str
    price_in: float      # per million input tokens
    price_out: float     # per million output tokens
    generate: object     # callable(request) -> answer text

    def cost(self, tokens_in, tokens_out):
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000


@dataclass
class Budget:
    """Per-tenant cap. Checked BEFORE dispatch: a cap is a gate, not a dashboard."""
    limit: float
    spent: float = 0.0

    def remaining(self):
        return self.limit - self.spent

    def charge(self, amount):
        self.spent += amount


@dataclass
class Result:
    status: str                 # "ok" | "refused_budget" | "floor_not_met"
    answer: str = ""
    tier: str = ""
    cost: float = 0.0
    hops: int = 0
    trail: list = field(default_factory=list)


def classify_task(request):
    """Deterministic task classifier. Callers may declare the class; otherwise guess.

    Deliberately simple. The design does not depend on this being right, only on it
    being cheap and auditable. A model deciding which model to use is a second
    inference call and a second failure mode.
    """
    if request.get("task"):
        return request["task"]
    text = request["prompt"].lower()
    if "```" in text or "write a function" in text:
        return "code"
    if "extract" in text or "as json" in text:
        return "extract"
    if "according to" in text or "context:" in text:
        return "rag"
    if "summar" in text:
        return "summarise"
    return "classify"


class Router:
    def __init__(self, ladder, budgets, floors=None):
        self.ladder = ladder
        self.budgets = budgets
        self.floors = floors or build_floors()
        self.ledger = []        # one row per request: the observability feed

    def route(self, tenant, request):
        task = classify_task(request)
        start = START_RUNG.get(task, 0)
        budget = self.budgets[tenant]
        prompt_tokens = tokens(request["prompt"])
        est_out = EST_OUTPUT_TOKENS.get(task, 200)
        trail, spent, hops = [], 0.0, 0
        result = None

        for tier in self.ladder[start:]:                       # cheapest-first
            est = tier.cost(prompt_tokens, est_out)
            if est > budget.remaining():
                trail.append("%s: est %.6f > remaining %.6f -> stop" % (
                    tier.name, est, budget.remaining()))
                result = Result("refused_budget", trail=trail, cost=spent, hops=hops)
                break                                          # the cap is a gate

            answer = tier.generate(request)
            actual = tier.cost(prompt_tokens, tokens(answer))
            budget.charge(actual)                              # failed attempts cost money too
            spent += actual
            hops += 1

            passed, reason = quality_floor(task, request, answer, self.floors)
            trail.append("%s: %s (%s)" % (tier.name, "pass" if passed else "MISS", reason))
            if passed:
                result = Result("ok", answer, tier.name, spent, hops, trail)
                break                                          # cheap answer, verified
            # floor rejected it -> escalate to the next, more capable tier

        if result is None:                                     # ran out of ladder
            trail.append("ladder exhausted: no tier cleared the floor")
            result = Result("floor_not_met", trail=trail, cost=spent, hops=hops)

        self.ledger.append({"tenant": tenant, "task": task, "status": result.status,
                            "tier": result.tier, "hops": result.hops, "cost": result.cost,
                            "started_on": self.ladder[start].name})
        return result


# --------------------------------------------------------------------------- fake fleet

def make_fake_fleet():
    """Three fake models with different capability levels, for an offline demo.

    Each demo request carries a hidden `difficulty` (1-3) plus a correct answer and
    a plausibly-wrong one. A fake model returns the correct answer only if its
    capability is at least the difficulty. The ROUTER NEVER READS `difficulty`: it
    only sees the answer and the verdict of the quality floor, exactly as in production.
    """
    def model(capability):
        def generate(request):
            return request["good"] if capability >= request["difficulty"] else request["bad"]
        return generate

    return [Tier(cfg["name"], cfg["price_in"], cfg["price_out"], model(level))
            for level, cfg in enumerate(LADDER_CONFIG, start=1)]


DEDUPE_GOOD = ("def dedupe(xs):\n    seen = set()\n"
               "    return [x for x in xs if not (x in seen or seen.add(x))]\n")
DEDUPE_BAD = "def dedupe(xs):\n    return list(set(xs))\n"

DEMO_REQUESTS = [
    ("claims-team", {
        "prompt": "Is this email a complaint, a question or praise? 'My claim has been "
                  "pending for six weeks and nobody answers the phone.'",
        "labels": ["complaint", "question", "praise"],
        "difficulty": 1, "good": "complaint", "bad": "It reads like a complaint to me."}),
    ("claims-team", {
        "prompt": "Extract invoice_id and total as JSON from: 'Invoice INV-1042 ... "
                  "amount due 1,890.00 SGD'",
        "required_fields": ["invoice_id", "total"],
        "difficulty": 1,
        "good": '{"invoice_id": "INV-1042", "total": "1890.00"}',
        "bad": '{"invoice_id": "INV-1042"}'}),
    ("claims-team", {
        "prompt": "Extract policy_no, insured and excess as JSON from this scanned, "
                  "two-column schedule with a handwritten amendment ...",
        "required_fields": ["policy_no", "insured", "excess"],
        "difficulty": 2,
        "good": '{"policy_no": "P-88213", "insured": "Tan Wei Ming", "excess": "500"}',
        "bad": '{"policy_no": "P-88213", "insured": "Tan Wei Ming", "excess": ""}'}),
    ("claims-team", {
        "prompt": "Context: [kb-12] key rotation policy, [kb-31] exceptions process. "
                  "According to the policy, how often must signing keys rotate?",
        "context_ids": ["kb-12", "kb-31"],
        "difficulty": 1,
        "good": "Signing keys must rotate every 90 days [kb-12].",
        "bad": "Signing keys must rotate every 90 days [kb-77]."}),
    ("claims-team", {
        "prompt": "Context: [kb-12] key rotation policy, [kb-31] exceptions process. "
                  "According to both documents, who can approve an exception during a freeze?",
        "context_ids": ["kb-12", "kb-31"],
        "difficulty": 3,
        "good": "Only the CISO can approve an exception during a freeze [kb-31], and the "
                "rotation clock keeps running while it is in force [kb-12].",
        "bad": "The platform lead can approve it [kb-40]."}),
    ("claims-team", {
        "prompt": "Summarise this incident ticket for the weekly ops review ...",
        "must_mention": ["P1", "database", "failover"],
        "difficulty": 2,
        "good": "P1 incident: the primary database failed and failover took nine minutes.",
        "bad": "There was an incident and it was resolved."}),
    ("claims-team", {
        "prompt": "Write a function dedupe(xs) that removes duplicates and keeps first-seen order.",
        "smoke_test": "assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]",
        "difficulty": 2, "good": DEDUPE_GOOD, "bad": DEDUPE_BAD}),
    ("intern-sandbox", {
        "prompt": "Is this email a complaint, a question or praise? 'Thanks, the new portal "
                  "is much faster.'",
        "labels": ["complaint", "question", "praise"],
        "difficulty": 1, "good": "praise", "bad": "Sounds positive."}),
    ("intern-sandbox", {
        "prompt": "Write a function dedupe(xs) that removes duplicates and keeps first-seen order.",
        "smoke_test": "assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]",
        "difficulty": 3, "good": DEDUPE_GOOD, "bad": DEDUPE_BAD}),
]


# --------------------------------------------------------------------------- demo

def main():
    budgets = {name: Budget(limit) for name, limit in TENANT_BUDGETS.items()}
    router = Router(make_fake_fleet(), budgets)

    print("Per-request audit trail")
    print("-" * 78)
    for i, (tenant, request) in enumerate(DEMO_REQUESTS, start=1):
        result = router.route(tenant, request)
        row = router.ledger[-1]
        print("#%d  %-14s task=%-9s -> %-14s tier=%-8s hops=%d  cost=%.6f" % (
            i, tenant, row["task"], result.status, result.tier or "-", result.hops, result.cost))
        for step in result.trail:
            print("      " + step)

    ledger = router.ledger
    served = [r for r in ledger if r["status"] == "ok"]
    escalated = [r for r in served if r["hops"] > 1]
    tier_mix = Counter(r["tier"] for r in served)
    spend = defaultdict(float)
    for r in ledger:
        spend[r["tenant"]] += r["cost"]

    print()
    print("What the gate lets you observe")
    print("-" * 78)
    print("requests: %d   served: %d   refused (budget): %d   floor not met: %d" % (
        len(ledger), len(served),
        sum(r["status"] == "refused_budget" for r in ledger),
        sum(r["status"] == "floor_not_met" for r in ledger)))
    print("tier mix (served):  " + "   ".join(
        "%s=%d" % (t.name, tier_mix.get(t.name, 0)) for t in router.ladder))
    print("escalation rate:    %d of %d served needed more than one hop" % (
        len(escalated), len(served)))
    for tenant, budget in budgets.items():
        print("spend %-15s %.6f of %.6f cap" % (tenant + ":", spend[tenant], budget.limit))

    # What the same traffic costs if every request goes straight to the top tier.
    # Compare like with like: only the requests the router actually served.
    top = router.ladder[-1]
    served_reqs = [req for (_, req), row in zip(DEMO_REQUESTS, ledger) if row["status"] == "ok"]
    all_frontier = sum(top.cost(tokens(req["prompt"]), tokens(req["good"]))
                       for req in served_reqs)
    print()
    print("The %d served requests sent straight to '%s': %.6f   routed: %.6f" % (
        len(served_reqs), top.name, all_frontier, sum(r["cost"] for r in served)))
    print("(Placeholder prices and a fake fleet: this shows the mechanism, not a saving")
    print(" you can quote. Put your own prices and traffic in to get a real number.)")


if __name__ == "__main__":
    main()
