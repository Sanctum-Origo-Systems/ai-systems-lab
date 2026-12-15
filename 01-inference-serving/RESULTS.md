# 01: Inference serving results

Local experiments on one RTX 4090, with two models. The AWS experiments, 5 and 6, haven't run (#108).

- **[Part 1](#part-1-the-27b-model-as-a-gguf-file):** every experiment, on 13 and 14 December 2026, with a 4-bit 27B model through vLLM's GGUF plugin.
- **[Part 2](#part-2-qwen35-9b-the-local-model-now):** the main measurements again, on 14 December 2026, with Qwen3.5-9B at 16-bit on plain vLLM. It is the model that `make up WS=01 BACKEND=gpu` serves now.

The two parts differ in model, size, format and engine setup. Never read a number of one against a number of the other as if only one of those had changed.

# Part 1: the 27B model as a GGUF file

The plan, with a prediction for each experiment and what would prove it wrong, was posted on [#107](https://github.com/Sanctum-Origo-Systems/ai-systems-lab/issues/107) before measuring, and so was every change to it.

## What we learned

1. **The admission service costs nothing measurable.** Throughput is the same with and without it, within 0.3%.
2. **A fixed cap on admitted requests protects the people you accept.** Capped at 12 at once, accepted requests start in about 2 to 3.5 s under overload. Without admission the wait is 9 s at 16 clients and 25 s at 32. The price is that half to four fifths of the requests give up after three retries.
3. **Watching the engine's queue fails when requests arrive together.** `engine_metrics` let all of 64 simultaneous requests through (#261).
4. **The default cap of 32 is too high for this engine.** It did no better than no admission until 64 clients.
5. **Reading prompts is the bottleneck on this setup,** at about 275 tokens/s. Every new prompt stalls the answers already being written.
6. **Requests take more cache than their length suggests,** and more again when a long prompt meets prefix caching. We predicted that wrong twice.
7. **A smaller batch keeps running answers flowing.** With 512 batched tokens instead of 2,048, a long prompt freezes them for 1.6 s instead of 3.9 s, at almost no cost.

## Setup

| | |
|---|---|
| GPU | RTX 4090, 24 GB, nothing else on it |
| Engine | vLLM 0.31.0 with the vLLM project's GGUF plugin, which vLLM calls experimental |
| Model | a community fine-tune of Qwen3.8-27B, 4-bit GGUF (Q4_K_M), text only, thinking off |
| Context | 8,192 tokens per request |
| Baseline | 8 requests at once (`max_num_seqs`), 2,048 batched tokens, chunked prefill and prefix caching on |

**How to read the tables**
- Each row pools 3 repeats, unless it says otherwise. Rates are the median repeat, with the lowest and highest in brackets.
- **First token** is what the client waited since its first attempt, with rejections and retries included.
- **Goodput** is output tokens per second from requests whose first token came within 2 s.
- **TPOT** is the time per output token after the first.
- A p99 is given only from 100 requests or more.
- Tokens are the engine's own count.

**How far to trust them**
- **The repeats are close to copies of each other.** Clients start together and the answers have the same length, so they move in waves. The small spread shows that the setup is repeatable, not that real traffic would behave the same.
- **Every load begins with all clients at once,** and most runs are short. That is hard on any policy that reacts late.
- **One model, one engine version, one GPU.** The slow prompt reading may come from the plugin, so first-token times shouldn't be expected from another model or format.
- **The client ran on the same machine.** Over all runs the GPU never passed 73 °C or slowed down for heat. It was at its power limit at times, which is normal for this card.
- 2 of the 3,685 answers in experiments 0, 1 and 2 that should all have had the same length ended early.

## 0. What does the admission layer cost?

**Nothing measurable.** The same requests went straight to vLLM and through admission with the policy `off`.

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| direct | direct | 1 | 24 | 100.0 | 0.25 | n/a | 21.0 | 0.04 | 46 (46 to 46) | 46 (46 to 46) | 0 | 4 | 0 |
| direct | direct | 4 | 48 | 100.0 | 0.89 | n/a | 30.9 | 0.05 | 117 (117 to 117) | 117 (117 to 117) | 0 | 16 | 0 |
| direct | direct | 8 | 96 | 100.0 | 1.73 | n/a | 48.3 | 0.07 | 146 (146 to 146) | 146 (146 to 146) | 0 | 32 | 0 |
| direct | direct | 16 | 144 | 100.0 | 15.62 | 15.79 | 48.8 | 0.18 | 146 (146 to 146) | 24 (24 to 24) | 8 | 32 | 0 |
| through-admission | service | 1 | 24 | 100.0 | 0.25 | n/a | 21.0 | 0.04 | 46 (46 to 46) | 46 (46 to 46) | 0 | 4 | 0 |
| through-admission | service | 4 | 48 | 100.0 | 0.89 | n/a | 30.9 | 0.05 | 117 (117 to 117) | 117 (117 to 117) | 0 | 16 | 0 |
| through-admission | service | 8 | 96 | 100.0 | 1.73 | n/a | 48.3 | 0.07 | 146 (146 to 146) | 146 (146 to 146) | 0 | 32 | 0 |
| through-admission | service | 16 | 144 | 100.0 | 15.62 | 15.78 | 48.8 | 0.18 | 146 (146 to 146) | 24 (24 to 24) | 8 | 32 | 0 |

An earlier test had reached only 90 tokens/s through admission against 159 without. That was the prompts, not admission. With the mixed set in `bench/prompts.jsonl`, both ways give 86 tokens/s at 8 clients:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| direct | prompt-set | 1 | 90 | 100.0 | 0.44 | n/a | 20.9 | 0.03 | 39 (39 to 39) | 39 (39 to 39) | 0 | 4 | 0 |
| direct | prompt-set | 4 | 90 | 100.0 | 0.70 | n/a | 44.2 | 0.43 | 77 (76 to 77) | 77 (76 to 77) | 0 | 16 | 0 |
| direct | prompt-set | 8 | 90 | 100.0 | 1.29 | n/a | 78.2 | 0.80 | 86 (86 to 87) | 69 (64 to 75) | 0 | 32 | 0 |
| direct | prompt-set | 16 | 90 | 100.0 | 5.00 | n/a | 78.3 | 0.81 | 87 (86 to 87) | 4 (3 to 7) | 8 | 32 | 0 |
| through-admission | prompt-set | 1 | 90 | 100.0 | 0.45 | n/a | 21.0 | 0.04 | 39 (39 to 39) | 39 (39 to 39) | 0 | 4 | 0 |
| through-admission | prompt-set | 4 | 90 | 100.0 | 0.76 | n/a | 43.9 | 0.41 | 77 (77 to 77) | 77 (77 to 77) | 0 | 16 | 0 |
| through-admission | prompt-set | 8 | 90 | 100.0 | 1.30 | n/a | 78.3 | 0.81 | 86 (86 to 87) | 75 (70 to 81) | 0 | 32 | 0 |
| through-admission | prompt-set | 16 | 90 | 100.0 | 5.29 | n/a | 84.0 | 0.80 | 86 (86 to 86) | 4 (3 to 4) | 8 | 32 | 0 |

The mixed set is slower because its prompts take time to read. Time to first token is a straight line in prompt length, about 3.6 ms per token from 53 to 317 tokens. The set's 4,841 prompt tokens take about 18 s, on top of about 27 s of writing.

## 1 and 7. What does admission buy under overload, and is it worth reading the engine's metrics?

**A cap sized to the engine buys short waits for the requests it accepts.** Reading the engine's queue doesn't work here, because the check comes before the burst shows up in it.

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| off | service | 8 | 192 | 100.0 | 1.72 | 1.77 | 48.2 | 0.06 | 130 (130 to 130) | 130 (130 to 130) | 0 | 32 | 0 |
| off | service | 16 | 192 | 100.0 | 9.42 | 9.60 | 49.3 | 0.18 | 130 (130 to 131) | 16 (16 to 16) | 8 | 32 | 0 |
| off | service | 32 | 192 | 100.0 | 25.12 | 25.28 | 49.3 | 0.18 | 130 (130 to 130) | 16 (16 to 16) | 24 | 32 | 0 |
| off | service | 64 | 192 | 100.0 | 25.29 | 56.70 | 49.3 | 0.18 | 130 (129 to 130) | 16 (16 to 16) | 56 | 32 | 0 |
| token-budget-default | service | 8 | 192 | 100.0 | 1.72 | 1.79 | 48.2 | 0.06 | 130 (130 to 130) | 130 (130 to 130) | 0 | 32 | 0 |
| token-budget-default | service | 16 | 192 | 100.0 | 9.42 | 9.60 | 49.3 | 0.18 | 130 (130 to 131) | 16 (16 to 16) | 8 | 32 | 0 |
| token-budget-default | service | 32 | 192 | 100.0 | 25.11 | 25.29 | 49.3 | 0.18 | 130 (130 to 130) | 16 (16 to 16) | 24 | 32 | 0 |
| token-budget-default | service | 64 | 192 | 50.0 | 9.62 | n/a | 49.3 | 0.18 | 130 (130 to 130) | 33 (33 to 33) | 24 | 32 | 0 |
| token-budget-12 | service | 8 | 192 | 100.0 | 1.72 | 1.79 | 48.2 | 0.06 | 130 (130 to 130) | 130 (130 to 130) | 0 | 32 | 0 |
| token-budget-12 | service | 16 | 192 | 51.6 | 1.74 | n/a | 51.0 | 0.25 | 123 (123 to 123) | 75 (75 to 75) | 4 | 32 | 0 |
| token-budget-12 | service | 32 | 192 | 31.3 | 3.43 | n/a | 50.9 | 0.20 | 125 (119 to 125) | 50 (44 to 50) | 4 | 32 | 0 |
| token-budget-12 | service | 64 | 192 | 18.8 | 1.76 | n/a | 49.3 | 0.18 | 121 (121 to 121) | 81 (81 to 81) | 4 | 32 | 0 |
| engine-metrics | service | 8 | 192 | 100.0 | 1.72 | 1.80 | 48.2 | 0.06 | 130 (130 to 130) | 130 (130 to 130) | 0 | 32 | 0 |
| engine-metrics | service | 16 | 192 | 92.7 | 8.83 | 11.34 | 52.6 | 0.34 | 128 (125 to 128) | 21 (21 to 24) | 8 | 32 | 0 |
| engine-metrics | service | 32 | 192 | 50.0 | 9.63 | n/a | 49.3 | 0.18 | 130 (130 to 130) | 33 (33 to 33) | 24 | 32 | 0 |
| engine-metrics | service | 64 | 192 | 100.0 | 25.42 | 56.77 | 51.9 | 0.36 | 130 (130 to 130) | 16 (16 to 16) | 56 | 32 | 0 |

- **`off`:** the queue builds in the engine. Throughput stays at 130 tokens/s, but almost nothing starts within 2 s.
- **`token_budget` with the default cap of 32:** the same as `off` up to 32 clients, because 8 run and 24 wait.
- **`token_budget` capped at 12:** 8 run and 4 wait. Goodput is 3 to 5 times higher than `off`, for 4 to 7% less throughput.
- **`engine_metrics`:** allows 4 waiting, yet 24 to 56 were waiting in the engine.

| Prediction | Result |
|---|---|
| With `off`, waits grow with clients | Right |
| With admission, accepted requests start within 2 s at the same throughput | Only for the cap of 12 at 16 and 64 clients. At 32 the median is 3.4 s, and throughput drops 4 to 7% |
| The default `token_budget` lets a queue build | Right |
| Tuned, the two policies are close | **Wrong.** The tuned cap is much better |

**A follow-up, designed after seeing this result.** Answers of 32 to 224 tokens break up the waves:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| off | service | 32 | 288 | 100.0 | 23.38 | 28.20 | 58.6 | 0.21 | 128 (128 to 128) | 11 (10 to 12) | 24 | 32 | 0 |
| token-budget-12 | service | 32 | 288 | 20.5 | 4.17 | n/a | 54.6 | 0.21 | 116 (114 to 124) | 48 (43 to 51) | 4 | 32 | 0 |
| engine-metrics | service | 32 | 288 | 35.4 | 12.26 | 28.61 | 56.5 | 0.21 | 123 (119 to 125) | 31 (24 to 33) | 24 | 32 | 0 |

`engine_metrics` still let 24 requests wait. They came from the first moment, when 32 clients start together. So the prediction that mixed lengths would fix it was wrong too. These runs say little about requests that arrive steadily.

### Does fair dispatch protect a light caller?

**Yes.** A caller with 2 clients runs beside one with 32. With 8 dispatch slots the queue forms in our service, which takes turns between callers. With 64 it forms in vLLM, which is first come, first served. The clients column counts the heavy caller's.

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| slots-8 | light | 32 | 36 | 100.0 | 9.01 | n/a | 48.3 | 0.06 | 20 (18 to 22) | 8 (4 to 13) | 0 | 32 | 0 |
| slots-8 | heavy | 32 | 187 | 100.0 | 25.32 | 33.19 | 48.3 | 0.06 | 101 (98 to 105) | 11 (10 to 12) | 0 | 32 | 0 |
| slots-64 | light | 32 | 36 | 100.0 | 25.13 | n/a | 49.3 | 0.18 | 9 (8 to 9) | 1 (0 to 2) | 26 | 32 | 0 |
| slots-64 | heavy | 32 | 503 | 100.0 | 25.18 | 33.06 | 49.3 | 0.18 | 121 (118 to 122) | 5 (0 to 5) | 26 | 32 | 0 |

The light caller's median wait is 2.8 times shorter (9.0 against 25.1 s). It either gets a slot at once (about 2 s) or waits for a running request to end (about 9 s), because nothing is interrupted.

### Can batch work run underneath interactive work?

**Yes, at a cost.** 4 interactive clients run alone, then beside 32 batch clients, which is what the clients column counts.

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| slots-8 | interactive | 0 | 72 | 100.0 | 0.89 | n/a | 30.9 | 0.05 | 106 (106 to 106) | 106 (106 to 106) | 0 | 16 | 0 |
| slots-8 | interactive | 32 | 72 | 100.0 | 1.80 | n/a | 48.3 | 0.06 | 39 (39 to 43) | 20 (18 to 24) | 0 | 32 | 0 |
| slots-8 | batch | 32 | 142 | 100.0 | 33.13 | 41.05 | 48.3 | 0.06 | 80 (80 to 80) | 7 (7 to 7) | 0 | 32 | 0 |

Total throughput rises from 106 to 119 tokens/s. The median interactive wait doubles from 0.9 to 1.8 s, and many requests wait 9 to 10 s for a running batch request to finish.

### Does a disconnect free the engine?

**Yes, at once.** 16 clients left in the middle of their answers. The engine was empty after 0.12, 0.11 and 0.24 s.

## 2. What do the engine's settings trade?

**More requests at once gives more total output, until about 16.** 32 clients, 256 tokens out, straight to the engine:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| seqs-4 | direct | 32 | 144 | 100.0 | 44.71 | 62.24 | 31.4 | 0.16 | 117 (117 to 117) | 10 (10 to 10) | 28 | 16 | 0 |
| seqs-8 | direct | 32 | 144 | 100.0 | 29.81 | 43.84 | 48.8 | 0.18 | 146 (146 to 146) | 24 (24 to 24) | 24 | 32 | 0 |
| seqs-16 | direct | 32 | 144 | 100.0 | 25.81 | 26.00 | 75.7 | 0.21 | 182 (181 to 182) | 0 (0 to 0) | 16 | 65 | 0 |
| seqs-24 | direct | 32 | 144 | 100.0 | 5.08 | 37.24 | 110.9 | 0.24 | 185 (185 to 185) | 0 (0 to 0) | 8 | 98 | 0 |

From 16 to 24 throughput gains 2%, and the cache is 98% full. Few or no requests start within 2 s, because 32 clients are more than any of these settings can run.

**Batched tokens and chunked prefill.** 4 steady streams run alone, then beside a client that keeps sending prompts of about 3,000 tokens. The clients column counts the second kind:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 512-chunked | steady | 0 | 24 | 100.0 | 0.89 | n/a | 30.9 | 0.05 | 100 (100 to 101) | 100 (100 to 101) | 0 | 16 | 0 |
| 512-chunked | steady | 1 | 24 | 100.0 | 0.92 | n/a | 283.7 | 1.58 | 12 (12 to 12) | 7 (6 to 7) | 1 | 26 | 0 |
| 512-chunked | long | 1 | 12 | 100.0 | 11.53 | n/a | 47.6 | 0.06 | 2 (2 to 2) | 0 (0 to 0) | 1 | 26 | 0 |
| 2048-chunked | steady | 0 | 24 | 100.0 | 0.89 | n/a | 30.9 | 0.04 | 100 (100 to 100) | 100 (100 to 100) | 0 | 16 | 0 |
| 2048-chunked | steady | 1 | 24 | 100.0 | 0.91 | n/a | 363.9 | 3.89 | 10 (10 to 10) | 5 (5 to 5) | 0 | 29 | 0 |
| 2048-chunked | long | 1 | 15 | 100.0 | 11.36 | n/a | 47.6 | 0.06 | 2 (2 to 2) | 0 (0 to 0) | 0 | 29 | 0 |
| 8192-chunked | steady | 0 | 24 | 100.0 | 0.89 | n/a | 31.0 | 0.05 | 100 (100 to 100) | 100 (100 to 100) | 0 | 19 | 0 |
| 8192-chunked | steady | 1 | 24 | 100.0 | 0.91 | n/a | 346.2 | 5.52 | 10 (10 to 10) | 5 (5 to 5) | 0 | 31 | 0 |
| 8192-chunked | long | 1 | 15 | 100.0 | 11.34 | n/a | 47.6 | 0.05 | 2 (2 to 2) | 0 (0 to 0) | 0 | 31 | 0 |

**Smaller batches shorten the freezes, as predicted.** While a long prompt is read, running answers stop for 1.6 s with 512 batched tokens, 3.9 s with 2,048 and 5.5 s with 8,192. The long prompt itself starts after 11.5, 11.4 and 11.3 s. So 512 looks like the better setting for this engine. Either way, one client with long prompts cuts the steady streams from 100 to 10 or 12 tokens/s.

**Chunked prefill off has no result.** With prefix caching on, vLLM 0.31.0 doesn't start without it for a model with fixed-state layers.

## 3. How much cache does a request use, and when does preemption start?

**Preemption started earlier than we predicted. Requests with longer prompts take more cache than our formula says, most likely because of prefix caching.** 16 requests grow together to 2,300 or 3,100 tokens:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| seqs-16 | total-2300 | 16 | 48 | 100.0 | 36.42 | n/a | 99.5 | 5.99 | 129 (129 to 133) | 0 (0 to 0) | 13 | 100 | 11 |
| seqs-16 | total-3100 | 16 | 48 | 100.0 | 36.44 | n/a | 109.6 | 6.03 | 118 (113 to 118) | 0 (0 to 0) | 13 | 100 | 35 |

This model has ordinary attention in 16 of its 64 layers, which takes 64 KiB per token, in blocks of 784 tokens. The other 48 layers keep a fixed state per request, which fills 3 more blocks. The cache holds 101 blocks. So we expected a request of T tokens to need **ceil(T / 784) + 3 blocks**. 16 requests of 2,300 tokens would then take 96 blocks and fit. They didn't: every repeat filled the cache and preempted 3 or 4 times.

**The second guess was wrong too.** We then expected 6 fixed blocks instead of 3 for any request over one block, and tested one request at a time:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| one-request | total-700 | 1 | 3 | 100.0 | 0.25 | n/a | 21.0 | 0.04 | 47 (47 to 47) | 47 (47 to 47) | 0 | 4 | 0 |
| one-request | total-1500 | 1 | 3 | 100.0 | 0.25 | n/a | 21.0 | 0.04 | 47 (47 to 47) | 47 (47 to 47) | 0 | 5 | 0 |
| one-request | total-2300 | 1 | 3 | 100.0 | 0.25 | n/a | 21.0 | 0.04 | 47 (47 to 47) | 47 (47 to 47) | 0 | 6 | 0 |
| one-request | total-3100 | 1 | 3 | 100.0 | 0.25 | n/a | 21.0 | 0.05 | 47 (47 to 47) | 47 (47 to 47) | 0 | 7 | 0 |

That is the first formula exactly: 4, 5, 6 and 7 blocks. The difference is the prompt. These had 66 tokens, less than one block. The preempted ones had about 820. Going back over all single requests:

| Prefix caching | Prompt | Formula | Measured |
|---|---|---|---|
| on | 66 tokens, growing to 700, 1,500, 2,300 and 3,100 | 4, 5, 6, 7 | 4, 5, 6, 7 |
| off | about 3,100 | 7 | 7 |
| off | about 3,430 | 8 | 8 |
| on | about 3,100 | 7 | **13** |
| on | about 3,430 | 8 | **14** |

So the formula holds with prefix caching off, or for prompts shorter than one block. With caching on, longer prompts took 6 blocks more. In the batching runs of experiment 2, 3,100-token prompts took 3 to 6 more, depending on the batch size. The likely reason is that the engine keeps extra copies of the fixed state for reuse. **That explanation fits the data but wasn't tested:** the test would be to repeat the preemption runs with prefix caching off.

The usual estimate, cache size divided by bytes per token, is much further off. It gives room for about 79,000 tokens, and the 16 requests of 2,300 that overflowed are only 37,000.

## 4. What does prefix caching save?

**Most of the wait for a long shared start, and nothing for a short one.** One client, then 8, with a shared start of about 3,000 tokens:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| off | 3000-short-ending | 1 | 24 | 100.0 | 11.27 | n/a | 20.9 | 0.02 | 1 (1 to 1) | 0 (0 to 0) | 0 | 7 | 0 |
| off | 3000-long-ending | 1 | 24 | 100.0 | 12.49 | n/a | 20.9 | 0.02 | 1 (1 to 1) | 0 (0 to 0) | 0 | 8 | 0 |
| off | lab-system-prompt | 1 | 24 | 100.0 | 0.38 | n/a | 20.9 | 0.02 | 23 (23 to 23) | 23 (23 to 23) | 0 | 4 | 0 |
| off | 3000-short-ending-8 | 8 | 24 | 100.0 | 56.89 | n/a | 1762.6 | 7.45 | 1 (1 to 1) | 0 (0 to 0) | 6 | 56 | 0 |
| on | 3000-short-ending | 1 | 24 | 100.0 | 2.75 | n/a | 20.9 | 0.02 | 4 (4 to 4) | 0 (0 to 0) | 0 | 13 | 0 |
| on | 3000-long-ending | 1 | 24 | 100.0 | 3.98 | n/a | 20.9 | 0.02 | 2 (2 to 2) | 0 (0 to 0) | 0 | 14 | 0 |
| on | lab-system-prompt | 1 | 24 | 100.0 | 0.38 | n/a | 20.9 | 0.02 | 23 (23 to 23) | 23 (23 to 23) | 0 | 4 | 0 |
| on | 3000-short-ending-8 | 8 | 24 | 100.0 | 22.90 | n/a | 175.0 | 1.96 | 4 (4 to 4) | 0 (0 to 0) | 7 | 38 | 0 |

- **Short ending:** the first request takes 11.3 s, the rest 2.75 s. With 8 at once the median falls from 57 to 23 s.
- **Longer ending (330 tokens):** the first two requests take 12.5 s, the rest 4.0 s. We had predicted no saving. The engine seems to save the state at the end of the shared part only once it has seen it twice.
- **The lab's own system prompt** is about 40 tokens. Less than one block of 784 is never reused, so it gains nothing.

## 8. Which signal scales up first?

**Queue depth**, as predicted. This is a replay of a synthetic trace and needs no GPU:

| Signal | Scales up before it is needed by (s) | Decisions |
|---|---|---|
| Queue depth | 20 | 11 |
| Waiting requests | 10 | 8 |
| Cache use | -10 (too late) | 12 |

## 9. Does the dashboard name the cause?

**Yes, for all three faults, one run each.** The readings are the "Likely cause" panel's own query, every 15 s.

| Fault | Readings |
|---|---|
| Quiet, before each fault | "No queue, steady tokens" 9 of 9 |
| Out of cache: 16 clients, 5,600-token prompts | "Out of cache" 6 of 9, "Sequence cap" 3 of 9 |
| Sequence cap: 32 clients, short requests | "Sequence cap" 9 of 9 |
| Long prompts beside 4 running streams | "Long prompts stall running streams" 9 of 9 |

While the cache fills up, and whenever it dips below 80%, the panel says "Sequence cap". In the third fault, none of the 4 running streams finished a 512-token answer in 3 minutes. 8 requests in the first fault ended as errors, because the client gives up after 300 s without a reply.

With this engine, ordinary prompts of 300 tokens already stall other streams for about a second. So the third answer will show up often, and correctly.

## Power

At 8 requests at once the card draws 388 W and writes 146 tokens/s: **0.74 kWh per million output tokens**. One request at a time takes 2.2 kWh. That is the GPU alone, with short prompts.

## Reproduce part 1

The raw files are in [results/](results/), in the folders named after the experiments. They come from commit `4e31b95`, the last one that has the GGUF plugin and these loads: the current runner's loads and baselines are those of part 2.

```bash
git switch --detach 4e31b95
uv run python -m lab_serving.bench.experiments overhead overload --model "<what the model is>"
uv run python -m lab_serving.bench.report --pool 01-inference-serving/results/overload/*.json
uv run python -m lab_serving.bench.replay 01-inference-serving/bench/traces/burst.jsonl
```

`diagnosis` needs the monitoring stack first: `make up WS=00 OBS=gpu`. All experiments together took 3.5 hours of load, plus engine restarts.

# Part 2: Qwen3.5-9B, the local model now

The predictions were posted on [#264](https://github.com/Sanctum-Origo-Systems/ai-systems-lab/issues/264) before these runs.

## What we learned from it

1. **The admission service still costs nothing measurable,** now at 766 tokens/s instead of 146.
2. **A cap of 20, 16 running and 4 waiting, gives accepted requests their first word in 0.1 s.** Without a cap it takes 2.8 s at 32 clients and 8.2 s at 64. The slowest 1 in 100 takes 4 to 5 s, because it was refused first and tried again. A third to three fifths of the requests give up, and output drops by 11 to 17%.
3. **The old cap of 32 does nothing for 32 clients,** and at 64 it still leaves 16 requests waiting in the engine.
4. **Prompts are no longer the bottleneck.** A 3,000-token prompt starts after 0.4 s instead of 11 s.
5. **More requests at once costs each of them little here,** because writing is limited by reading the weights, which all requests share. 32 at once write 1.7 times as much as 16. The limit is the cache.

## Setup of part 2

| | |
|---|---|
| GPU | the same RTX 4090, nothing else on it |
| Engine | vLLM 0.31.0, unchanged image |
| Model | Qwen/Qwen3.5-9B at revision `c202236`, 16-bit, text only, thinking off |
| Context | 8,192 tokens per request |
| Baseline | 16 requests at once, 2,048 batched tokens, chunked prefill and prefix caching on |
| Cache | 160 blocks of 528 tokens |

The tables read as in part 1, with 3 repeats per row. The same limits apply: clients start together, the repeats are close to copies of each other, and steady traffic wasn't tested.

## Does admission cost throughput?

**No.** The same requests straight to vLLM and through admission with the policy `off`:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| direct | direct | 1 | 12 | 100.0 | 0.05 | n/a | 17.6 | 0.03 | 56 (56 to 57) | 56 (56 to 57) | 0 | 3 | 0 |
| direct | direct | 8 | 96 | 100.0 | 0.08 | n/a | 19.4 | 0.04 | 407 (407 to 407) | 407 (407 to 407) | 0 | 20 | 0 |
| direct | direct | 16 | 192 | 100.0 | 0.12 | 0.16 | 20.5 | 0.03 | 766 (766 to 767) | 766 (766 to 767) | 0 | 40 | 0 |
| direct | direct | 32 | 288 | 100.0 | 5.42 | 5.47 | 20.5 | 0.04 | 768 (768 to 768) | 128 (128 to 128) | 16 | 40 | 0 |
| through-admission | service | 1 | 12 | 100.0 | 0.05 | n/a | 17.6 | 0.04 | 56 (56 to 56) | 56 (56 to 56) | 0 | 3 | 0 |
| through-admission | service | 8 | 96 | 100.0 | 0.08 | n/a | 19.4 | 0.04 | 407 (407 to 407) | 407 (407 to 407) | 0 | 20 | 0 |
| through-admission | service | 16 | 192 | 100.0 | 0.13 | 0.15 | 20.5 | 0.04 | 765 (765 to 766) | 765 (765 to 766) | 0 | 40 | 0 |
| through-admission | service | 32 | 288 | 100.0 | 5.43 | 5.47 | 20.5 | 0.04 | 769 (768 to 769) | 128 (128 to 128) | 16 | 40 | 0 |

| Prediction | Result |
|---|---|
| Less than 3% | Right: 0.1% or less |

## Which admission cap?

**20: what the engine runs at once, plus 4.** 128-token answers, so one wave takes 2.7 s:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| engine-metrics | service | 16 | 384 | 100.0 | 0.12 | 0.27 | 20.6 | 0.04 | 743 (741 to 745) | 743 (741 to 745) | 0 | 40 | 0 |
| engine-metrics | service | 32 | 384 | 90.4 | 2.49 | 5.54 | 20.7 | 0.04 | 707 (702 to 733) | 312 (306 to 347) | 16 | 40 | 0 |
| engine-metrics | service | 64 | 384 | 66.7 | 5.27 | 8.50 | 20.6 | 0.04 | 671 (669 to 698) | 127 (127 to 128) | 48 | 40 | 0 |
| off | service | 16 | 384 | 100.0 | 0.13 | 0.18 | 20.5 | 0.04 | 751 (751 to 751) | 751 (751 to 751) | 0 | 40 | 0 |
| off | service | 32 | 384 | 100.0 | 2.80 | 2.84 | 20.5 | 0.04 | 757 (756 to 758) | 95 (95 to 95) | 16 | 40 | 0 |
| off | service | 64 | 384 | 100.0 | 8.15 | 8.25 | 20.6 | 0.04 | 757 (757 to 759) | 95 (95 to 95) | 48 | 40 | 0 |
| token-budget-20 | service | 16 | 384 | 100.0 | 0.12 | 0.17 | 20.5 | 0.04 | 751 (751 to 753) | 751 (751 to 753) | 0 | 40 | 0 |
| token-budget-20 | service | 32 | 384 | 65.6 | 0.12 | 4.25 | 20.6 | 0.04 | 675 (675 to 675) | 514 (514 to 515) | 4 | 40 | 0 |
| token-budget-20 | service | 64 | 384 | 40.6 | 0.15 | 4.97 | 20.5 | 0.04 | 630 (629 to 630) | 387 (387 to 388) | 4 | 40 | 0 |
| token-budget-32 | service | 16 | 384 | 100.0 | 0.13 | 0.20 | 20.4 | 0.04 | 751 (750 to 752) | 751 (750 to 752) | 0 | 40 | 0 |
| token-budget-32 | service | 32 | 384 | 100.0 | 2.80 | 2.85 | 20.5 | 0.04 | 757 (757 to 759) | 95 (95 to 95) | 16 | 40 | 0 |
| token-budget-32 | service | 64 | 384 | 50.0 | 2.80 | 2.86 | 20.5 | 0.04 | 754 (753 to 755) | 189 (188 to 189) | 16 | 40 | 0 |

- **`token-budget-20`** has 5.4 times the goodput of `off` at 32 clients and 4.1 times at 64.
- **`token-budget-32`** is the same as `off` at 32 clients: 16 run and 16 wait.
- **`engine-metrics`** lets the first burst through, as in part 1 (#261).

| Prediction | Result |
|---|---|
| 20 has the shortest wait for the first token | Right |
| It loses less than 10% of the output | **Wrong.** 11% at 32 clients and 17% at 64. Clients that were refused wait before they try again, and slots stay empty meanwhile |

An early version of this table had an arm called "default" that was meant to use a cap of 32. It used 20, because the new preset fills in what an arm doesn't set. Its files were deleted and the arm ran again as `token-budget-32`. Every arm now sets all the values its policy reads.

## How many requests at once?

**16, so that longer requests fit as well.** 48 clients, 256 tokens out, straight to the engine:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| seqs-16 | direct | 48 | 288 | 100.0 | 10.72 | 10.79 | 20.5 | 0.04 | 769 (769 to 770) | 128 (128 to 128) | 32 | 40 | 0 |
| seqs-24 | direct | 48 | 288 | 100.0 | 5.90 | 5.97 | 22.0 | 0.04 | 1064 (1062 to 1065) | 266 (265 to 266) | 24 | 60 | 0 |
| seqs-32 | direct | 48 | 288 | 100.0 | 0.23 | 6.27 | 23.3 | 0.06 | 1341 (1341 to 1343) | 894 (894 to 895) | 16 | 82 | 0 |
| seqs-8 | direct | 48 | 288 | 100.0 | 25.11 | 25.15 | 19.4 | 0.04 | 408 (408 to 408) | 34 (34 to 34) | 40 | 20 | 0 |

With requests this short, 32 at once is the better choice: 1.7 times the output for 14% more time per token. They use about 300 tokens each. The cache is what decides for longer ones:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| seqs-16 | total-2048-prompt-1000 | 16 | 48 | 100.0 | 0.98 | n/a | 21.8 | 0.16 | 703 (703 to 703) | 703 (703 to 703) | 10 | 70 | 0 |
| seqs-16 | total-3100-prompt-1000 | 16 | 48 | 100.0 | 0.99 | n/a | 21.8 | 0.16 | 718 (718 to 718) | 718 (718 to 718) | 10 | 90 | 0 |
| seqs-16 | total-2048-prompt-1900 | 16 | 48 | 100.0 | 1.71 | n/a | 28.8 | 0.20 | 377 (377 to 377) | 212 (212 to 212) | 13 | 73 | 0 |
| seqs-16 | total-3100-prompt-2950 | 16 | 48 | 100.0 | 2.71 | n/a | 35.1 | 0.21 | 290 (279 to 293) | 109 (105 to 110) | 14 | 96 | 4 |

16 requests of 2,048 tokens fit, whether most of that is prompt or answer. At 3,100 tokens they fit with short prompts, and with long ones the engine had to preempt 4 times in 3 runs. With 24 at once each request would have a third less room. **For a load known to be short, such as an eval with 250-token answers, `LAB_ENGINE_MAX_NUM_SEQS=32` is the better setting,** with the cap and the dispatch slots raised to match.

| Prediction | Result |
|---|---|
| 16 gives at least 1.7 times the output of 8 | Right: 1.9 times |
| Output still grows at 32, and so does the time per token | Right, but that time grows by only 14% from 16 to 32 |

**The token budget stays at 32,768.** That is exactly 16 requests of 2,048 tokens, the case that fits with room to spare.

| Prediction | Result |
|---|---|
| 16 requests of 2,048 tokens fit without preemption | Right |
| 16 of 3,100 don't | **Only with long prompts,** and then barely |

## Which batch size?

**vLLM's default of 2,048.** 4 steady streams alone, then beside a client that keeps sending prompts of about 3,000 tokens. The clients column counts the second kind:

| arm | load | clients | requests | ok % | first token p50 (s) | first token p99 (s) | TPOT p50 (ms) | longest gap p50 (s) | output tok/s | goodput tok/s | waiting in engine, max | cache used, max % | preemptions |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 2048-chunked | steady | 0 | 48 | 100.0 | 0.06 | n/a | 19.2 | 0.04 | 206 (206 to 206) | 206 (206 to 206) | 0 | 10 | 0 |
| 2048-chunked | steady | 1 | 48 | 100.0 | 0.20 | n/a | 25.8 | 0.15 | 151 (150 to 151) | 151 (150 to 151) | 0 | 19 | 0 |
| 2048-chunked | long | 1 | 84 | 100.0 | 0.38 | n/a | 19.1 | 0.03 | 33 (33 to 33) | 33 (33 to 33) | 0 | 19 | 0 |
| 512-chunked | steady | 0 | 48 | 100.0 | 0.06 | n/a | 19.2 | 0.04 | 206 (206 to 206) | 206 (206 to 206) | 0 | 10 | 0 |
| 512-chunked | steady | 1 | 48 | 100.0 | 0.07 | n/a | 23.9 | 0.06 | 167 (165 to 167) | 167 (165 to 167) | 0 | 17 | 0 |
| 512-chunked | long | 1 | 69 | 100.0 | 0.48 | n/a | 19.1 | 0.03 | 30 (30 to 30) | 30 (30 to 30) | 0 | 17 | 0 |
| 8192-chunked | steady | 0 | 48 | 100.0 | 0.06 | n/a | 19.2 | 0.04 | 206 (206 to 206) | 206 (206 to 206) | 0 | 10 | 0 |
| 8192-chunked | steady | 1 | 48 | 100.0 | 0.07 | n/a | 26.6 | 0.25 | 148 (148 to 148) | 148 (148 to 148) | 0 | 18 | 0 |
| 8192-chunked | long | 1 | 85 | 100.0 | 0.37 | n/a | 19.1 | 0.03 | 32 (32 to 34) | 32 (32 to 34) | 0 | 18 | 0 |

A long prompt holds up running answers for 0.06 s with 512, 0.15 s with 2,048 and 0.25 s with 8,192. In part 1 that was 1.6 to 5.5 s, and 512 was clearly better. Here nobody would notice any of them, and with 512 the long prompt itself waits 0.48 s instead of 0.38 s.

| Prediction | Result |
|---|---|
| The longest freeze stays under 0.5 s with 2,048 | Right |
| 512 delays the long prompt | Right, by a quarter |

## Power in part 2

At 16 requests at once the card draws 298 W and writes 766 tokens/s: **0.11 kWh per million output tokens**. One request at a time takes 1.5 kWh. That is the GPU alone, with short prompts.

## Reproduce part 2

The raw files are in [results/qwen3.5-9b/](results/qwen3.5-9b/). The runner's baseline is the preset.

```bash
uv run python -m lab_serving.bench.experiments overhead overload preemption batching max-num-seqs \
  --model "Qwen3.5-9B, 16-bit" --out 01-inference-serving/results/qwen3.5-9b
uv run python -m lab_serving.bench.report --pool 01-inference-serving/results/qwen3.5-9b/overload/*.json
```

For a quick look at one running configuration, `make bench WS=01` runs the mixed prompt set.
