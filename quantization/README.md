# Quantization: does it cut the bill per *correct* answer?

Companion code for **[Does Quantization Actually Cut Your Inference Bill?](https://vexpose.blog/)** on vExpose.blog.

Quantization almost always wins on cost per token. Whether it wins on cost per **correct** answer is a question you have to answer on your own task, and most teams never set up the experiment that could. A comparison that reports throughput and cost but not accuracy is half an experiment. An accuracy check that reports "same score" without saying whether it *could* have detected a regression is worse than half.

| File | What it shows |
|------|---------------|
| [`benchmark.py`](./benchmark.py) | Throughput and **delivered** cost per precision: same prompts, same `max_tokens`, same concurrency, cost from measured GPU-seconds against the hourly rate you supply. |
| [`eval_quality.py`](./eval_quality.py) | The quality floor. Computes the minimum detectable effect for your sample size, and gates two scores as PASS / FAIL / **INCONCLUSIVE**. |

Standard library only. Python 3.9+.

## 1. How short is your ruler?

Run this before you run anything else. It needs no model.

```bash
python3 eval_quality.py mde --n 300 --baseline-acc 0.90
```

```
With 300 examples per precision near 90% accuracy, the smallest gap this eval
can reliably detect is about 6.9 points (alpha 0.05, power 0.80).

Examples needed per precision to detect a regression of:
   5.0 points  ->      566
   3.0 points  ->     1570
   2.0 points  ->     3532
   1.0 points  ->    14128
   0.5 points  ->    56512
```

This is arithmetic, not a measurement: a two-proportion test at 5% significance and 80% power. It is why a 300-question eval that shows "no difference" has not shown much.

## 2. Measure delivered cost under load

Serve the same model at each precision behind an OpenAI-compatible endpoint (vLLM or equivalent), then:

```bash
python3 benchmark.py \
  --endpoint bf16=http://gpu-a:8000/v1@my-model-bf16 \
  --endpoint fp8=http://gpu-b:8000/v1@my-model-fp8 \
  --endpoint int4=http://gpu-c:8000/v1@my-model-awq \
  --dataset my_task.jsonl --concurrency 64 \
  --gpu-hour-usd <your fully-loaded rate per GPU>
```

It prints wall time, output tokens per second, GPU-seconds, cost per 1,000 answers, cost per million billed tokens, and an index against the first endpoint (baseline = 100).

- **Use the concurrency you actually run.** Batch headroom is where most of quantization's gain, and most of its risk, hides.
- **`--gpu-hour-usd` has no default.** No price ships with this repo; without it the cost columns read `n/a`.
- **`--dataset`** is a JSONL file with a `prompt` field per line. Use your real task. Without it the script falls back to synthetic filler prompts, which is fine for a smoke test and useless for a decision.
- **Run the precisions on identical hardware,** one at a time if you only have one GPU.

No GPU to hand? Smoke-test the plumbing against the mock in [`../tokens-per-second`](../tokens-per-second):

```bash
python3 ../tokens-per-second/mock_server.py --port 8091 &
python3 benchmark.py --endpoint mock=http://127.0.0.1:8091/v1 --requests 64 --max-tokens 32 --concurrency 16
```

That proves the script runs. It tells you nothing about quantization.

## 3. Score the same task, then gate it

```bash
# one line per example: {"prompt": "...", "expect": "..."}
python3 eval_quality.py run --base-url http://gpu-a:8000/v1 --model my-model-bf16 --dataset my_task.jsonl
python3 eval_quality.py run --base-url http://gpu-b:8000/v1 --model my-model-fp8  --dataset my_task.jsonl

python3 eval_quality.py gate --baseline 272/300 --candidate 270/300 --max-regression 2
```

```
baseline   272/300 = 90.7%
candidate  270/300 = 90.0%
regression +0.7 points  (95% CI -4.1 to +5.5)
floor      a regression larger than 2.0 points is unacceptable
INCONCLUSIVE: this eval cannot rule out a regression of up to 5.5 points.
  The honest sentence is 'we ruled out a regression larger than 5.5 points',
  not 'we saw no difference'.
  To reliably detect a 2.0-point regression near 91% accuracy you need about
  3321 examples per precision (you have 300).
```

The scores in that example are the 300-question comparison discussed in the post, typed in by hand to show the gate's output. Nothing here was measured by this repo.

The gate has three verdicts:

| Verdict | Meaning | Exit code |
|---------|---------|-----------|
| `PASS` | The eval rules out a regression larger than the one you said you would regret. | 0 |
| `FAIL` | The eval shows a regression larger than that. | 1 |
| `INCONCLUSIVE` | The eval is too small to tell. **This is not a pass.** | 1 |

The non-zero exit on `INCONCLUSIVE` is deliberate, so the gate can sit in CI without laundering a short ruler into an approval.

## Notes on the method

- The interval on the regression uses Newcombe's hybrid score method, which behaves better than a plain normal interval when accuracy sits near 100%, where good models live.
- The default scorer in `run` is a case-insensitive "expected string appears in the answer". Replace `is_correct()` with the scorer your task deserves. The statistics do not care how you decide "correct", only that you decide it the same way for every precision.
- The maths treats the two precisions as independent samples. Scoring both on the *same* examples and using a paired test (McNemar) is more sensitive and would need fewer examples. Treat the sample sizes here as a conservative ceiling.
- `--max-regression` is a business decision, not a statistical one. Pick the drop you would actually regret before you look at the results.
