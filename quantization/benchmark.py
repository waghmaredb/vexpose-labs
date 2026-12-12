"""
Throughput and DELIVERED cost per precision, measured under the concurrency you run.

Companion code for:
  https://vexpose.blog/  (Does Quantization Actually Cut Your Inference Bill?)

Cost per token is a unit price. This measures what you actually pay: GPU-seconds
consumed to produce a fixed set of answers, multiplied by the fully-loaded hourly
rate YOU supply. Serve the same model at each precision behind an OpenAI-compatible
endpoint (vLLM or equivalent), then:

    python3 benchmark.py \\
        --endpoint bf16=http://gpu-a:8000/v1@my-model-bf16 \\
        --endpoint fp8=http://gpu-b:8000/v1@my-model-fp8 \\
        --endpoint int4=http://gpu-c:8000/v1@my-model-awq \\
        --dataset my_task.jsonl --concurrency 64 --gpu-hour-usd <your rate>

The first --endpoint is the baseline; cost is also shown indexed to it (baseline = 100).

Rules this script enforces so the comparison is fair:
  * every precision gets the SAME prompts, the SAME max_tokens, the SAME concurrency;
  * throughput is measured under load, because batch headroom is where most of
    quantization's gain (and most of its risk) hides;
  * no price is built in. Without --gpu-hour-usd the cost columns stay empty.

This is half the experiment. A cheaper precision is only a win if the answers are
still right: run eval_quality.py on the same task before you bank the saving.

Standard library only. Python 3.9+.
"""

import argparse
import json
import threading
import time
import urllib.request


def load_prompts(path, synthetic_n, prompt_tokens):
    if path:
        with open(path) as fh:
            return [json.loads(line)["prompt"] for line in fh if line.strip()]
    filler = "lorem " * max(1, prompt_tokens - 4)
    return ["Continue this text (%d). %s" % (i, filler) for i in range(synthetic_n)]


def complete(base_url, model, api_key, prompt, max_tokens, timeout):
    """One streamed completion. Returns (completion_tokens, prompt_tokens or None)."""
    body = json.dumps({
        "model": model, "temperature": 0, "max_tokens": max_tokens, "stream": True,
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", body, headers)
    chunks, usage = 0, {}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            event = json.loads(data)
            usage = event.get("usage") or usage
            for choice in event.get("choices") or []:
                if (choice.get("delta") or {}).get("content"):
                    chunks += 1
    return usage.get("completion_tokens") or chunks, usage.get("prompt_tokens")


def run_endpoint(base_url, model, args, prompts):
    """Drain the prompt list with `concurrency` workers. Returns measured totals."""
    todo = list(enumerate(prompts))
    lock = threading.Lock()
    totals = {"answers": 0, "out": 0, "in": 0, "in_known": True, "errors": 0}

    def worker():
        while True:
            with lock:
                if not todo:
                    return
                _, prompt = todo.pop()
            try:
                out, inp = complete(base_url, model, args.api_key, prompt,
                                    args.max_tokens, args.timeout)
            except Exception:
                with lock:
                    totals["errors"] += 1
                continue
            with lock:
                totals["answers"] += 1
                totals["out"] += out
                if inp is None:
                    totals["in_known"] = False
                else:
                    totals["in"] += inp

    complete(base_url, model, args.api_key, prompts[0], 8, args.timeout)     # warm-up
    threads = [threading.Thread(target=worker) for _ in range(args.concurrency)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    totals["wall"] = time.perf_counter() - t0
    return totals


def parse_endpoint(spec, default_model):
    name, _, rest = spec.partition("=")
    url, _, model = rest.partition("@")
    if not name or not url:
        raise SystemExit("bad --endpoint %r, expected NAME=BASE_URL[@MODEL]" % spec)
    return name, url, model or default_model


def main():
    ap = argparse.ArgumentParser(description="Delivered cost per precision, under load.")
    ap.add_argument("--endpoint", action="append", required=True, metavar="NAME=BASE_URL[@MODEL]",
                    help="repeat once per precision; the first is the baseline")
    ap.add_argument("--model", default="default", help="model name when an endpoint gives none")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--dataset", help='JSONL with a "prompt" field per line (use your real task)')
    ap.add_argument("--requests", type=int, default=256, help="synthetic prompts if no --dataset")
    ap.add_argument("--prompt-tokens", type=int, default=512, help="synthetic prompt length")
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--concurrency", type=int, default=64, help="the concurrency you actually run")
    ap.add_argument("--gpus", type=int, default=1, help="GPUs behind each endpoint")
    ap.add_argument("--gpu-hour-usd", type=float, default=None,
                    help="fully-loaded hourly cost of ONE GPU (no default: supply your own)")
    ap.add_argument("--timeout", type=float, default=600.0)
    args = ap.parse_args()

    prompts = load_prompts(args.dataset, args.requests, args.prompt_tokens)
    endpoints = [parse_endpoint(spec, args.model) for spec in args.endpoint]

    print("%d prompts, max_tokens %d, concurrency %d, %d GPU(s) per endpoint" % (
        len(prompts), args.max_tokens, args.concurrency, args.gpus))
    print()
    print("%-10s %9s %11s %9s %13s %14s %8s" % (
        "precision", "wall (s)", "out tok/s", "GPU-sec", "$/1k answers", "$/M billed tok", "index"))

    baseline_cost = None
    notes = []
    for name, url, model in endpoints:
        t = run_endpoint(url, model, args, prompts)
        gpu_seconds = t["wall"] * args.gpus
        tok_s = t["out"] / t["wall"] if t["wall"] else 0.0
        per_1k = per_m = index = "n/a"
        if args.gpu_hour_usd and t["answers"]:
            cost = gpu_seconds / 3600.0 * args.gpu_hour_usd          # what the run cost you
            per_answer = cost / t["answers"]
            per_1k = "%.4f" % (per_answer * 1000)
            billed = t["out"] + (t["in"] if t["in_known"] else 0)
            per_m = "%.4f" % (cost / billed * 1e6)
            if baseline_cost is None:
                baseline_cost = per_answer
            index = "%.0f" % (100 * per_answer / baseline_cost)
        print("%-10s %9.1f %11.1f %9.1f %13s %14s %8s" % (
            name, t["wall"], tok_s, gpu_seconds, per_1k, per_m, index))
        if t["errors"]:
            notes.append("%s: %d request(s) failed and were excluded. Fix before comparing." % (
                name, t["errors"]))
        if not t["in_known"]:
            notes.append("%s: endpoint did not report prompt_tokens, so $/M billed tok counts "
                         "output tokens only." % name)

    print()
    print("index = delivered cost per answer, relative to the first endpoint (= 100).")
    if not args.gpu_hour_usd:
        print("Cost columns are n/a: pass --gpu-hour-usd with your fully-loaded rate per GPU.")
    for note in notes:
        print("note: " + note)
    print()
    print("Next: python3 eval_quality.py gate ... on the same task. Cheaper per token is only")
    print("a win if it is still right per answer.")


if __name__ == "__main__":
    main()
