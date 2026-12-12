"""
The quality floor for a quantization comparison, sized so it can actually catch a regression.

Companion code for:
  https://vexpose.blog/  (Does Quantization Actually Cut Your Inference Bill?)

"We saw no difference" is a statement about your ruler. "There is no difference" is a
statement about the world. This script keeps the two apart. It answers three questions:

  mde    How small a regression CAN an eval of this size detect?
             python3 eval_quality.py mde --n 300 --baseline-acc 0.90

  gate   Given two scores, what did the eval actually rule out?
             python3 eval_quality.py gate --baseline 272/300 --candidate 270/300 --max-regression 2

  run    Score one precision against an OpenAI-compatible endpoint on YOUR task.
             python3 eval_quality.py run --base-url http://localhost:8000/v1 --model m \\
                 --dataset my_task.jsonl

The gate has three verdicts, not two:

  PASS          the eval rules out a regression larger than the one you said you'd regret
  FAIL          the eval shows a regression larger than that
  INCONCLUSIVE  the eval is too small to tell. This is not a pass.

Standard library only. Python 3.9+.
"""

import argparse
import json
import math
import urllib.request
from statistics import NormalDist

Z = NormalDist().inv_cdf


def mde(n, p, alpha=0.05, power=0.80):
    """Minimum detectable difference between two accuracies, each measured on n
    independent examples, near accuracy p (two-sided test, normal approximation)."""
    return (Z(1 - alpha / 2) + Z(power)) * math.sqrt(2 * p * (1 - p) / n)


def n_required(delta, p, alpha=0.05, power=0.80):
    """Examples needed PER PRECISION to detect a difference of `delta` near accuracy p."""
    return math.ceil((Z(1 - alpha / 2) + Z(power)) ** 2 * 2 * p * (1 - p) / delta ** 2)


def wilson(k, n, alpha=0.05):
    """Wilson score interval for a proportion."""
    z = Z(1 - alpha / 2)
    phat = k / n
    denom = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return centre - half, centre + half


def regression_interval(kb, nb, kc, nc, alpha=0.05):
    """Confidence interval for (baseline accuracy - candidate accuracy).
    Newcombe's hybrid score method: better behaved than a plain normal interval
    when accuracies sit near 0 or 1, which is where good models live."""
    pb, pc = kb / nb, kc / nc
    lb, ub = wilson(kb, nb, alpha)
    lc, uc = wilson(kc, nc, alpha)
    diff = pb - pc
    lower = diff - math.sqrt((pb - lb) ** 2 + (uc - pc) ** 2)
    upper = diff + math.sqrt((ub - pb) ** 2 + (pc - lc) ** 2)
    return diff, lower, upper


def gate(kb, nb, kc, nc, max_regression, alpha=0.05, power=0.80):
    """Return (verdict, lines). `max_regression` is a fraction, e.g. 0.02 for two points."""
    diff, lower, upper = regression_interval(kb, nb, kc, nc, alpha)
    pb = kb / nb
    lines = [
        "baseline   %d/%d = %.1f%%" % (kb, nb, 100 * pb),
        "candidate  %d/%d = %.1f%%" % (kc, nc, 100 * kc / nc),
        "regression %+.1f points  (%d%% CI %+.1f to %+.1f)" % (
            100 * diff, round(100 * (1 - alpha)), 100 * lower, 100 * upper),
        "floor      a regression larger than %.1f points is unacceptable" % (100 * max_regression),
    ]
    if upper <= max_regression:
        verdict = "PASS"
        lines.append("PASS: the eval rules out a regression larger than %.1f points." % (100 * upper))
    elif lower > max_regression:
        verdict = "FAIL"
        lines.append("FAIL: the regression is at least %.1f points." % (100 * lower))
    else:
        verdict = "INCONCLUSIVE"
        need = n_required(max_regression, pb, alpha, power)
        lines.append("INCONCLUSIVE: this eval cannot rule out a regression of up to %.1f points." % (
            100 * upper))
        lines.append("  The honest sentence is 'we ruled out a regression larger than %.1f points',"
                     % (100 * upper))
        lines.append("  not 'we saw no difference'.")
        lines.append("  To reliably detect a %.1f-point regression near %.0f%% accuracy you need about"
                     % (100 * max_regression, 100 * pb))
        lines.append("  %d examples per precision (you have %d)." % (need, min(nb, nc)))
    return verdict, lines


# --------------------------------------------------------------------------- scoring

def ask(base_url, model, api_key, prompt, max_tokens, timeout):
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", body, headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)["choices"][0]["message"]["content"]


def is_correct(answer, expect):
    """Default scorer: the expected string appears in the answer (case-insensitive).
    Replace this with the scorer your task deserves. The statistics do not care how
    you decide 'correct', only that you decide it the same way for every precision."""
    return expect.strip().lower() in answer.strip().lower()


def cmd_run(args):
    correct = total = 0
    with open(args.dataset) as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)          # {"prompt": "...", "expect": "..."}
            answer = ask(args.base_url, args.model, args.api_key, row["prompt"],
                         args.max_tokens, args.timeout)
            correct += is_correct(answer, row["expect"])
            total += 1
    lo, hi = wilson(correct, total)
    print("%s: %d/%d = %.1f%%  (95%% CI %.1f%% to %.1f%%)" % (
        args.model, correct, total, 100 * correct / total, 100 * lo, 100 * hi))
    print("Pass this to the gate as  %d/%d" % (correct, total))


def cmd_mde(args):
    d = mde(args.n, args.baseline_acc, args.alpha, args.power)
    print("With %d examples per precision near %.0f%% accuracy, the smallest gap this eval" % (
        args.n, 100 * args.baseline_acc))
    print("can reliably detect is about %.1f points (alpha %.2f, power %.2f)." % (
        100 * d, args.alpha, args.power))
    print()
    print("Examples needed per precision to detect a regression of:")
    for points in (5, 3, 2, 1, 0.5):
        print("  %4.1f points  ->  %7d" % (points, n_required(points / 100, args.baseline_acc,
                                                              args.alpha, args.power)))


def parse_score(text):
    k, n = text.split("/")
    return int(k), int(n)


def cmd_gate(args):
    kb, nb = parse_score(args.baseline)
    kc, nc = parse_score(args.candidate)
    verdict, lines = gate(kb, nb, kc, nc, args.max_regression / 100, args.alpha, args.power)
    print("\n".join(lines))
    raise SystemExit(0 if verdict == "PASS" else 1)     # usable as a CI gate


def main():
    ap = argparse.ArgumentParser(description="Quality floor with a declared resolution.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("mde", help="what can an eval of this size detect?")
    p.add_argument("--n", type=int, required=True, help="examples per precision")
    p.add_argument("--baseline-acc", type=float, default=0.90)
    p.set_defaults(fn=cmd_mde)

    p = sub.add_parser("gate", help="PASS / FAIL / INCONCLUSIVE for two scores")
    p.add_argument("--baseline", required=True, help="correct/total for the unquantized model")
    p.add_argument("--candidate", required=True, help="correct/total for the quantized model")
    p.add_argument("--max-regression", type=float, default=2.0,
                   help="largest regression you would accept, in points (default 2)")
    p.set_defaults(fn=cmd_gate)

    p = sub.add_parser("run", help="score one precision on a JSONL task file")
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--api-key", default="")
    p.add_argument("--dataset", required=True, help='JSONL of {"prompt": ..., "expect": ...}')
    p.add_argument("--max-tokens", type=int, default=256)
    p.add_argument("--timeout", type=float, default=300.0)
    p.set_defaults(fn=cmd_run)

    for parser in sub.choices.values():
        parser.add_argument("--alpha", type=float, default=0.05)
        parser.add_argument("--power", type=float, default=0.80)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
