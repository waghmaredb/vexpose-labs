# Tokens per second is not throughput: find the knee

Companion code for **[The Benchmark Files: Tokens Per Second Is Not Throughput](https://vexpose.blog/)** on vExpose.blog.

The headline tokens-per-second figure is single-stream decode speed: one request on an idle GPU. Production batches many requests per forward pass, so aggregate throughput climbs far above that figure as concurrency rises, then flattens, then drags latency off a cliff. Your capacity is the throughput at the **knee**: the last concurrency level whose p99 latency still clears your SLO.

| File | What it shows |
|------|---------------|
| [`sweep.py`](./sweep.py) | A concurrency sweep against any OpenAI-compatible endpoint. Per level: aggregate tok/s, TTFT p50/p99, inter-token latency p50/p99, cost per million output tokens. Finds the knee. |
| [`mock_server.py`](./mock_server.py) | A mock endpoint that behaves like a continuously-batching GPU, so the shape is visible with no hardware. Not a measurement of anything. |

## See the shape with no GPU

Standard library only. Python 3.9+. Takes about a minute.

```bash
python3 sweep.py --mock
```

```
MOCK SERVER: these rows show the mechanism only. They are not measurements.

 conc    agg tok/s   TTFT p50   TTFT p99   ITL p50   ITL p99  $/M out tok  SLO
    1         46.9       23ms       23ms    21.3ms    21.7ms          n/a  ok
    2         88.4       43ms       46ms    22.3ms    23.4ms          n/a  ok
    4        162.3       44ms       47ms    24.3ms    25.6ms          n/a  ok
    8        278.8       49ms       51ms    28.3ms    30.4ms          n/a  ok
   16        435.2       53ms       60ms    36.4ms    39.0ms          n/a  ok
   32        603.6       67ms      107ms    52.5ms    56.8ms          n/a  MISS
   64        607.2     3406ms     3445ms    52.5ms    56.2ms          n/a  MISS
  128        607.7    10131ms    10146ms    52.5ms    57.1ms          n/a  MISS

SLO: TTFT p99 <= 500 ms and ITL p99 <= 50 ms
Knee: concurrency 16. Capacity at your SLO = 435.2 aggregate tok/s.
Single-stream (concurrency 1) = 46.9 tok/s, so the headline figure is 9.3x off your capacity.
```

> **Every number above comes from the mock.** It is three lines of arithmetic (a forward pass costs a fixed amount plus a little per sequence, up to a maximum batch), chosen only to make the mechanism visible. It describes no real model, GPU or provider. Do not quote it.

What the shape shows, and what a real endpoint will show too:

- **Throughput rises almost linearly, then flattens.** The fixed per-pass cost is shared across the batch.
- **Inter-token latency creeps up** as the batch fills, because each pass takes longer.
- **Time-to-first-token falls off a cliff** once requests queue for a batch slot. Throughput has stopped rising by then, so everything to the right of the knee is latency for nothing.

## Measure your own stack

```bash
python3 sweep.py \
  --base-url http://localhost:8000/v1 --model my-model \
  --prompt-tokens 512 --output-tokens 256 \
  --ttft-slo-ms 500 --itl-slo-ms 50 \
  --gpu-hour-usd <your fully-loaded hourly rate>
```

Works with vLLM, TGI, llama.cpp server, or any endpoint that streams `/v1/chat/completions`.

- **Use your own prompt and output lengths.** The knee moves with both. `make_prompt()` only approximates a length; for a result you will defend, feed prompts sampled from real traffic.
- **Set the SLOs to the promise you made to users,** not to what the hardware happens to deliver.
- **`--gpu-hour-usd` is the rate you actually pay,** fully loaded. The cost column is `rate ÷ (tok/s × 3600) × 1,000,000` and is `n/a` until you supply it. No price ships with this repo.
- **Extend `--levels`** if the highest level still clears the SLO: you have not found the knee yet.

## Limits worth knowing

- **Closed loop.** Each worker waits for its response before sending the next request, so a stalling server also slows the load generator. Latency past the knee is a lower bound. [`../latency-benchmarking`](../latency-benchmarking) shows why. For open-loop arrival rates, drive the endpoint with a constant-rate generator instead.
- **Token counting.** The harness uses the server's `usage.completion_tokens` when the stream reports it, and otherwise counts content chunks, which matches tokens only on servers that stream one token per chunk.
- **Client overhead.** At high concurrency a Python thread per stream adds its own latency. Run the sweep from a machine with spare cores, not on the inference host.
- **Short runs are noisy.** Raise `--requests-per-worker` before trusting a p99.
