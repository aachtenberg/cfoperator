# CFOperator Suitability — muse-glimmer:30b vs gemma4:26b (incumbent)

**Endpoint:** `ubuntu-llm-01:11434` (AMD RX 7900 XTX 24 GB + RX 7900 XT 20 GB, ROCm), ollama **v0.40.13** | **Date:** 2026-12-03 | **Issue:** CFOP-840
**Incumbent:** `gemma4:26b` (26B-A4B MoE, Q4_K_M)
**Candidate:** `muse-glimmer:30b` (Meta, 29.6B dense, 52 layers, thinking on by default), at `30b-q4_K_M` (18 GB) and `30b-q8_0` (31 GB)

## Verdict: do not switch. gemma4:26b stays primary.

> **Update, same day (CFOP-841).** The reason below, that Muse never answers,
> is a property of the loop this report measured. The loop now tells Ollama the
> last round is final and retries an answer that is a tool call written as
> text. Under it Muse q4 gives a usable answer on 49/50 and the right status on
> 48/50, against gemma4's 50/50 and 47/50: level on this benchmark, at 66 s
> against 42 s. The verdict stands for now on speed and context, but this
> benchmark can no longer separate the two on accuracy. What can is the
> rejection rate of each model's filed findings in production (CFOP-845;
> gemma4's is 57% over 30 days). Numbers: `empty_response_sim.md`.

As production runs an investigation today, Muse Glimmer never produces an answer: 0/50 at q4 and
0/21 at q8. It makes one valid tool call per round for nine rounds, and on the tenth round, where
the tools are withheld, it writes a tenth tool call as text. That text is not empty, so the
empty-answer nudge never fires and the investigation ends with no STATUS line.

Told on that last round to answer (`--final-nudge`, the message production already sends to
OpenAI-compatible providers), it matches gemma4 on accuracy, but 5 answers in 50 are still a tool
call, it is half again slower, and it only fits the 7900 XTX alone at half the context.

| Investigation loop, production prompt, 5 scenarios x 10 | gemma4:26b | gemma4:26b + final step | muse q4 | muse q4 + final step | muse q8 (21 trials) |
|---|---|---|---|---|---|
| Usable STATUS line | **50/50** | **50/50** | 0/50 | 45/50 | 0/21 |
| Status correct | 46/50 | **47/50** | 0/50 [1] | 45/50 [1] | 0/21 [1] |
| Cites the deciding evidence | 44/50 | **49/50** | 2/50 | 44/50 | 3/21 |
| FIX parses on the first pass (needs_action answers) | 23/26 | 24/27 | none | **27/28** | none |
| Final answer is a tool call written as text | 0/50 | 0/50 | 50/50 | 5/50 | 21/21 |
| Final answer empty (recovered by the empty-answer nudge) | 37/50 | **0/50** | 0/50 | 0/50 | 0/21 |
| Trials that called a tool not in the schema | 0/50 | 5/50 | 0/50 | 0/50 | 0/21 |
| Hit the 10-round cap | 38/50 | 34/50 | 50/50 | 50/50 | 21/21 |
| Mean seconds per investigation | **41.1** | 41.7 | 44.0 | 63.7 | 65 (median) |

[1] An answer with no STATUS line parses as `monitoring`, which the node-flap scenario accepts. The
scorer therefore reports 10/50, 46/50 and 3/21; the row counts only answers that have a STATUS line.

Per scenario with the final-step message (status correct / evidence):

| scenario (expected) | gemma4:26b | muse q4 |
|---|---|---|
| loki-healthy (resolved) | 10/10, 10/10 | 8/10, 9/10 |
| oom-killed (needs_action) | **7/10** (3 monitoring), 10/10 | 10/10, 10/10 |
| disk-full (needs_action or escalate) | 10/10, 10/10 | 8/10, 9/10 |
| bad-rollout (needs_action) | 10/10, 10/10 | 10/10, 10/10 |
| node-flap-recovered (monitoring or resolved) | 10/10, 9/10 | 9/10, 6/10 |

Every Muse status miss in that table is a trial that answered with a tool call. Every trial that
did answer got the status right, including oom-killed, where gemma4 calls a container killed at its
memory limit `monitoring` 3 or 4 times in 10 (4/10 in the plain run).

Where Muse is better: it never called a tool that does not exist (0 in 121 trials; gemma4 5 in
100 today), its FIX blocks parse, and it reads oom-killed correctly. None of that is worth 5
unusable answers in 50 and a model that needs a production change before it answers at all.

## Quantization is not the cause (the q8 control)

The open question from CFOP-570 was whether Flint (UD-Q3_K_XL) and Nemotron (UD-IQ4_NL) wrote
tool calls as text because they were run at low quants. Muse at q8_0 fails exactly as it does at
q4_K_M: 21/21 final answers are a tool call. The behaviour is how the model responds to a turn
with no tools and no instruction, not damage from quantization.

## The final-step message helps gemma4 too

Production sends `FINAL_ANSWER_NUDGE` on the forced last round only to OpenAI-compatible
providers; for Ollama it withholds the tools and says nothing. Sending it to gemma4 took empty
final answers from 37/50 to 0/50 and evidence from 44/50 to 49/50, at the same latency (the
second pass the empty-answer nudge costs is no longer needed). The 5 invented-tool trials in that
run are not caused by the message: they happen in rounds before it is sent, where both gemma4
runs are identical, so 0/50 and 5/50 are the same rate measured twice.

## Placement on ubuntu-llm-01

| | context | cards | resident | decode |
|---|---|---|---|---|
| muse q4_K_M | 40960 | 7900 XTX alone | | 41.4 tok/s |
| muse q4_K_M | 49152 and up, incl. the host default 81920 | split XTX + XT | | 32.5 tok/s |
| muse q8_0 | 40960 | split XTX + XT, 53/53 layers on GPU, no spill to RAM | 28.2 GiB | 23 tok/s |

The deployable shape is q4 on the XTX alone, because the triage model and the voice model live on
the XT. That holds only up to a 40960 context, half the host's `OLLAMA_CONTEXT_LENGTH`. The sim's
largest prompt was 11.3k tokens, so the investigation loop itself fits. q8 is a control, not a
layout: with triage and the voice model it is about 48 GB against 44.

## Method notes

- Harness: `empty_response_sim.py --scenarios all --prompt production --trials 10 --nudge-retries 2`,
  Muse with `--num-ctx 40960`, gemma4 at the host default. `--final-nudge` appends
  `FINAL_ANSWER_NUDGE` on the tool-less last round. Both options are new in this change.
- The sim's tool-call-as-text detector did not know Muse's shape
  (`<atem:function_calls><atem:invoke name=...>`) and scored the first trials as clean answers. It
  was widened and the q4 run restarted, so every file here was scored by the fixed detector.
- The q8 run was cut to 22 trials (10 loki-healthy, 3 each of the rest), one of which errored. Two
  trials in disk-full were hit by another client loading gemma4:26b, which evicted q8: one timed
  out and one took 487 s. Mean seconds is skewed by that, so the table gives the median. The
  result did not need more trials: 21 of 21 failed the same way.
- GPU kept quiet: agent on DeepSeek and the local triage model off for the window, then restored.
  The voice model and a handful of chat calls from other clients shared the host throughout.
- gemma4 is slower than on 2026-10-30 (41.1 s against 29.3 s, every scenario). Not investigated;
  the same-day runs are the comparison.
- Latency bench, T1-T3 and `triage_eval.py` were not run: the plan reserved them for a quant that
  passed the sim.
- The `-dflash` tags (speculative-decoding drafter) were not tested; they are documented for MLX only.
- Evidence files: `empty_response_sim_cfop840_{gemma4-26b,gemma4-26b_final-nudge,muse-glimmer-30b-q4,muse-glimmer-30b-q4_final-nudge,muse-glimmer-30b-q8}.jsonl`.

## Follow-ups (not actioned here)

1. Send `FINAL_ANSWER_NUDGE` on Ollama's final round in production. On this sim it removes
   gemma4's empty final answers and the retry they cost.
2. A final answer that is only tool-call markup is as unusable as an empty one, and production
   treats it as an answer. Handling it like an empty answer would make this failure recoverable
   for any model, and visible in the stop-reason metrics.
