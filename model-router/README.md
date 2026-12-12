# Model router: cost-aware LLM routing behind one gate

Companion code for **[The Model Router: A Reference Architecture for Cost-Aware LLM Routing](https://vexpose.blog/)** on vExpose.blog.

Routing is usually treated as a model choice made once per feature. This treats it as an operating-model decision made in one place: a deterministic policy gate that starts every request on the cheapest tier willing to attempt it, verifies the answer against a task-specific quality floor, escalates only on a miss, and refuses anything the tenant cannot afford **before** the call is made.

| File | What it shows |
|------|---------------|
| [`router.py`](./router.py) | The policy gate: task classifier, fallback ladder, per-tenant budget cap checked pre-dispatch, and an audit trail per request. Includes a fake three-tier fleet so it runs offline. |
| [`eval_quality.py`](./eval_quality.py) | The quality floors: schema check for extraction, grounded-citation check for RAG, parse + smoke test for code, label check for classification, and a pluggable judge for subjective tasks. Self-tests when run directly. |

## Run it

No dependencies, no API keys, no network. Python 3.9+.

```bash
python3 eval_quality.py   # prove the floors reject what they should
python3 router.py         # route nine demo requests through the gate
```

Excerpt from `router.py`:

```
#3  claims-team    task=extract   -> ok             tier=mid      hops=2  cost=0.000376
      small: MISS (missing fields: excess)
      mid: pass (schema satisfied)
#5  claims-team    task=rag       -> ok             tier=frontier hops=3  cost=0.002805
      small: MISS (cites documents not in context: kb-40)
      mid: MISS (cites documents not in context: kb-40)
      frontier: pass (all citations grounded)
#9  intern-sandbox task=code      -> refused_budget tier=-        hops=0  cost=0.000000
      mid: est 0.004095 > remaining 0.000576 -> stop

tier mix (served):  small=4   mid=3   frontier=1
escalation rate:    3 of 8 served needed more than one hop
```

Three things to notice:

- **The classifier never had to be right.** Request 3 started on the small tier, the floor caught the missing field, and the gate escalated one rung. A wrong-but-cheap route cost one extra hop, not a wrong answer shipped.
- **The cap is a gate, not a dashboard.** Request 9 was refused before any spend, because the estimated cost exceeded what the tenant had left.
- **Failed attempts are charged.** Escalation is not free, which is why the escalation rate per task class is the number to watch. Near zero means the ladder starts too high. Climbing means the traffic mix shifted or a tier quietly degraded.

## Read this before quoting anything

> The prices in `LADDER_CONFIG` are **placeholders**: relative units, not any provider's list price. The fleet is fake: each "model" returns a prepared right or wrong answer based on a hidden difficulty the router never sees. The output shows the **mechanism**, not a saving you can quote. Put your own prices, traffic and floors in to get a real number.

## Making it real

- Replace `make_fake_fleet()` with clients for your actual models, cheapest first.
- Replace `tokens()` with your tokenizer and the placeholder prices with current ones.
- Wire `make_floor_summarise()` to a **mid-tier** judge. Judging with the frontier model you are trying to avoid calling defeats the exercise.
- Run candidate code in a sandbox. The `exec()` in `floor_code` is acceptable only because the demo is offline and the models are fakes.
- Put residency and PII rules in the gate so they filter the ladder before cost is considered.
- Persist `Budget` and the ledger. Here they live in memory.
