"""
Task-specific quality floors for the model router.

Companion code for:
  https://vexpose.blog/  (The Model Router: A Reference Architecture for Cost-Aware LLM Routing)

A router that routes cheap and never checks the answer is not saving money; it is
deferring the cost to whoever trusts the wrong answer downstream. The floor is the
verifier that makes cheap routing safe, and it is necessarily task-specific:

  extract    -> the answer parses as JSON and carries every required field
  rag        -> every citation points at a document that was actually in the context
  code       -> the answer parses AND passes a smoke test
  classify   -> the answer is one of the allowed labels
  summarise  -> subjective: needs a judge. Judge with a MID model, never the frontier
                model you are trying to avoid calling.

Every floor is deterministic, plain code you can read in a minute. Each returns
(passed, reason) so the router can log exactly why a tier was rejected.

Run this file directly to self-test the floors against known-good and known-bad answers:

    python3 eval_quality.py
"""

import ast
import json
import re


def floor_extract(request, answer):
    """Structured extraction: valid JSON object with every required field non-empty."""
    try:
        obj = json.loads(answer)
    except (ValueError, TypeError):
        return False, "not valid JSON"
    if not isinstance(obj, dict):
        return False, "JSON is not an object"
    missing = [k for k in request["required_fields"] if obj.get(k) in (None, "")]
    if missing:
        return False, "missing fields: " + ", ".join(missing)
    return True, "schema satisfied"


CITATION = re.compile(r"\[([A-Za-z0-9_-]+)\]")


def floor_rag(request, answer):
    """Grounded answer: at least one citation, and every cited id is in the context."""
    cited = CITATION.findall(answer)
    if not cited:
        return False, "no citations"
    known = set(request["context_ids"])
    unknown = [c for c in cited if c not in known]
    if unknown:
        return False, "cites documents not in context: " + ", ".join(unknown)
    return True, "all citations grounded"


def floor_code(request, answer):
    """Code: must parse, then pass the request's smoke test.

    The smoke test here runs with exec() because this demo is offline and the
    'models' are fakes. In production, run candidate code in a sandbox, never
    in the router's own process.
    """
    try:
        ast.parse(answer)
    except SyntaxError as exc:
        return False, "does not parse: %s" % exc.msg
    scope = {}
    try:
        exec(answer, scope)                      # noqa: S102 - offline demo only
        exec(request["smoke_test"], scope)       # raises AssertionError on a wrong result
    except AssertionError:
        return False, "smoke test failed"
    except Exception as exc:                     # any runtime error is a failed answer
        return False, "raised %s" % type(exc).__name__
    return True, "parses and passes smoke test"


def floor_classify(request, answer):
    """Classification: the answer must be exactly one of the allowed labels."""
    label = answer.strip().lower()
    if label not in request["labels"]:
        return False, "label %r not in allowed set" % label
    return True, "valid label"


def make_floor_summarise(judge):
    """Subjective tasks need a judge. `judge(request, answer) -> score in [0, 1]`.

    Wire the judge to a MID-tier model. Using your most expensive model to decide
    whether you needed your most expensive model defeats the exercise.
    """
    def floor_summarise(request, answer):
        score = judge(request, answer)
        threshold = request.get("judge_threshold", 0.7)
        if score < threshold:
            return False, "judge score %.2f below floor %.2f" % (score, threshold)
        return True, "judge score %.2f" % score
    return floor_summarise


def keyword_coverage_judge(request, answer):
    """Offline stand-in for a mid-model judge: share of must-mention facts present.

    Deterministic so the demo is reproducible. Replace with a real judge call.
    """
    facts = request["must_mention"]
    hit = sum(1 for f in facts if f.lower() in answer.lower())
    return hit / len(facts)


def build_floors(judge=keyword_coverage_judge):
    return {
        "extract": floor_extract,
        "rag": floor_rag,
        "code": floor_code,
        "classify": floor_classify,
        "summarise": make_floor_summarise(judge),
    }


def quality_floor(task, request, answer, floors=None):
    """Single entry point the router calls. Unknown task class = fail closed."""
    floors = floors or build_floors()
    if task not in floors:
        return False, "no floor defined for task class %r" % task
    return floors[task](request, answer)


# --------------------------------------------------------------------------- self-test

SELF_TEST = [
    ("extract", {"required_fields": ["invoice_id", "total"]},
     '{"invoice_id": "INV-1042", "total": "1890.00"}', True),
    ("extract", {"required_fields": ["invoice_id", "total"]},
     '{"invoice_id": "INV-1042"}', False),
    ("extract", {"required_fields": ["invoice_id", "total"]},
     "Invoice INV-1042, total 1890.00", False),
    ("rag", {"context_ids": ["kb-12", "kb-31"]},
     "Rotate the key every 90 days [kb-12].", True),
    ("rag", {"context_ids": ["kb-12", "kb-31"]},
     "Rotate the key every 90 days [kb-77].", False),
    ("rag", {"context_ids": ["kb-12", "kb-31"]},
     "Rotate the key every 90 days.", False),
    ("code", {"smoke_test": "assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]"},
     "def dedupe(xs):\n    seen = set()\n    return [x for x in xs if not (x in seen or seen.add(x))]\n", True),
    ("code", {"smoke_test": "assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]"},
     "def dedupe(xs):\n    return list(set(xs))\n", False),
    ("code", {"smoke_test": "assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]"},
     "def dedupe(xs)\n    return xs\n", False),
    ("classify", {"labels": ["complaint", "question", "praise"]}, "Complaint", True),
    ("classify", {"labels": ["complaint", "question", "praise"]}, "probably a complaint", False),
    ("summarise", {"must_mention": ["P1", "database", "failover"]},
     "P1 incident: the primary database failed and failover took nine minutes.", True),
    ("summarise", {"must_mention": ["P1", "database", "failover"]},
     "There was an incident and it was resolved.", False),
    ("translate", {}, "anything", False),      # no floor defined -> fail closed
]


if __name__ == "__main__":
    failures = 0
    print("%-10s %-8s %-8s %s" % ("task", "expect", "got", "reason"))
    for task, request, answer, expected in SELF_TEST:
        passed, reason = quality_floor(task, request, answer)
        ok = passed == expected
        failures += not ok
        print("%-10s %-8s %-8s %s%s" % (
            task, "pass" if expected else "reject", "pass" if passed else "reject",
            reason, "" if ok else "   <-- FLOOR IS WRONG"))
    print()
    if failures:
        raise SystemExit("%d floor(s) misbehaved" % failures)
    print("All %d floor checks behave as expected." % len(SELF_TEST))
