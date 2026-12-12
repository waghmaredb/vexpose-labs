"""
Concurrency sweep: find the knee, which is your real serving capacity.

Companion code for:
  https://vexpose.blog/  (The Benchmark Files: Tokens Per Second Is Not Throughput)

A headline tokens-per-second figure is single-stream decode speed: one request, one
GPU, nothing else happening. Your service never runs there. This sweeps concurrency
against any OpenAI-compatible endpoint and, at each level, records what the headline
omits:

  * aggregate output tokens per second across all concurrent requests
  * time-to-first-token (TTFT), p50 and p99
  * inter-token latency (ITL), p50 and p99
  * cost per million output tokens, from the hourly rate you actually pay

Capacity is the throughput at the LAST level whose p99 latency still clears your SLO.

See the shape with no GPU (starts a built-in mock; nothing it prints is a measurement):

    python3 sweep.py --mock

Measure your own stack:

    python3 sweep.py --base-url http://localhost:8000/v1 --model my-model \\
        --prompt-tokens 512 --output-tokens 256 \\
        --ttft-slo-ms 500 --itl-slo-ms 50 --gpu-hour-usd <your fully-loaded rate>

Standard library only. Python 3.9+.
"""

import argparse
import json
import threading
import time
import urllib.request


def percentile(values, p):
    if not values:
        return float("nan")
    vals = sorted(values)
    k = (len(vals) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def make_prompt(prompt_tokens):
    """Approximate a prompt of the requested length (about one token per short word).
    For exact control, replace this with prompts sampled from your own traffic."""
    return "Continue this text. " + ("lorem " * max(1, prompt_tokens - 4))


def one_request(base_url, model, api_key, prompt, output_tokens, timeout):
    """Stream one chat completion. Returns (ttft_s, [inter-token gaps], n_tokens)."""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": output_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", body, headers)

    t_send = time.perf_counter()
    arrivals, usage_tokens = [], None
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            event = json.loads(data)
            if event.get("usage"):
                usage_tokens = event["usage"].get("completion_tokens")
            for choice in event.get("choices") or []:
                if (choice.get("delta") or {}).get("content"):
                    arrivals.append(time.perf_counter())

    if not arrivals:
        raise RuntimeError("stream returned no content")
    ttft = arrivals[0] - t_send
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    # Prefer the server's own token count. Otherwise count content chunks, which
    # equals tokens on servers that stream one token per chunk (vLLM, TGI defaults).
    return ttft, gaps, usage_tokens or len(arrivals)


def run_level(args, concurrency, prompt):
    """Closed loop: `concurrency` workers, each sending requests back to back."""
    ttfts, gaps, tokens, errors = [], [], [0], [0]
    lock = threading.Lock()

    def worker():
        for _ in range(args.requests_per_worker):
            try:
                ttft, g, n = one_request(args.base_url, args.model, args.api_key,
                                         prompt, args.output_tokens, args.timeout)
            except Exception:
                with lock:
                    errors[0] += 1
                continue
            with lock:
                ttfts.append(ttft)
                gaps.extend(g)
                tokens[0] += n

    threads = [threading.Thread(target=worker) for _ in range(concurrency)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0

    return {
        "c": concurrency,
        "tok_s": tokens[0] / wall if wall else 0.0,
        "ttft_p50": percentile(ttfts, 50) * 1000, "ttft_p99": percentile(ttfts, 99) * 1000,
        "itl_p50": percentile(gaps, 50) * 1000, "itl_p99": percentile(gaps, 99) * 1000,
        "errors": errors[0], "requests": len(ttfts),
    }


def main():
    ap = argparse.ArgumentParser(description="Concurrency sweep with a knee finder.")
    ap.add_argument("--base-url", help="OpenAI-compatible base URL, e.g. http://localhost:8000/v1")
    ap.add_argument("--model", default="mock")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--mock", action="store_true", help="start the built-in mock server (no GPU)")
    ap.add_argument("--levels", default="1,2,4,8,16,32,64,128", help="concurrency levels to sweep")
    ap.add_argument("--prompt-tokens", type=int, default=512)
    ap.add_argument("--output-tokens", type=int, default=None, help="default 256 (64 with --mock)")
    ap.add_argument("--requests-per-worker", type=int, default=2)
    ap.add_argument("--ttft-slo-ms", type=float, default=500.0, help="p99 time-to-first-token SLO")
    ap.add_argument("--itl-slo-ms", type=float, default=50.0, help="p99 inter-token latency SLO")
    ap.add_argument("--gpu-hour-usd", type=float, default=None,
                    help="fully-loaded hourly cost of the hardware behind the endpoint")
    ap.add_argument("--timeout", type=float, default=600.0)
    args = ap.parse_args()

    if args.mock:
        import mock_server
        port = 8089
        mock_server.serve(port)
        args.base_url = "http://127.0.0.1:%d/v1" % port
        if args.output_tokens is None:
            args.output_tokens = 64
        print("MOCK SERVER: these rows show the mechanism only. They are not measurements.")
        print()
    elif not args.base_url:
        ap.error("give --base-url, or use --mock")
    if args.output_tokens is None:
        args.output_tokens = 256

    prompt = make_prompt(args.prompt_tokens)
    levels = [int(x) for x in args.levels.split(",")]

    one_request(args.base_url, args.model, args.api_key, prompt, 8, args.timeout)   # warm-up

    print("%5s %12s %10s %10s %9s %9s %12s  %s" % (
        "conc", "agg tok/s", "TTFT p50", "TTFT p99", "ITL p50", "ITL p99", "$/M out tok", "SLO"))
    rows, capacity = [], None
    for c in levels:
        r = run_level(args, c, prompt)
        rows.append(r)
        ok = r["requests"] > 0 and r["errors"] == 0 and \
            r["ttft_p99"] <= args.ttft_slo_ms and r["itl_p99"] <= args.itl_slo_ms
        if ok:
            capacity = r          # the LAST level that clears the SLO is the knee
        cost = "n/a"
        if args.gpu_hour_usd and r["tok_s"] > 0:
            cost = "%.3f" % (args.gpu_hour_usd / (r["tok_s"] * 3600.0) * 1e6)
        print("%5d %12.1f %8.0fms %8.0fms %7.1fms %7.1fms %12s  %s%s" % (
            c, r["tok_s"], r["ttft_p50"], r["ttft_p99"], r["itl_p50"], r["itl_p99"], cost,
            "ok" if ok else "MISS", "  (%d errors)" % r["errors"] if r["errors"] else ""))

    single = rows[0]
    print()
    print("SLO: TTFT p99 <= %.0f ms and ITL p99 <= %.0f ms" % (args.ttft_slo_ms, args.itl_slo_ms))
    if capacity is None:
        print("No level cleared the SLO. The endpoint cannot meet it even at concurrency %d." % levels[0])
    else:
        print("Knee: concurrency %d. Capacity at your SLO = %.1f aggregate tok/s." % (
            capacity["c"], capacity["tok_s"]))
        if single["c"] == 1 and single["tok_s"] > 0:
            print("Single-stream (concurrency 1) = %.1f tok/s, so the headline figure is %.1fx off "
                  "your capacity." % (single["tok_s"], capacity["tok_s"] / single["tok_s"]))
        if capacity is rows[-1]:
            print("The highest level swept still cleared the SLO: extend --levels to find the knee.")
    if not args.gpu_hour_usd:
        print("Cost column is n/a: pass --gpu-hour-usd with the rate you actually pay.")
    print()
    print("Closed-loop caveat: each worker waits for its response before sending the next request,")
    print("so a stalling server also slows the load. Treat latency past the knee as a lower bound.")
    print("See ../latency-benchmarking for why, and re-measure when prompt or output length changes.")


if __name__ == "__main__":
    main()
