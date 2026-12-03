# Empty-final-response simulation — investigation tool loop

**Date:** 2026-07-10 · **Harness:** `empty_response_sim.py` — replays the
`_chat_with_tools_inner` Ollama path with the real 50-tool schema payload
(`investigation_tool_schemas.json`, dumped from the deployed pod), the real
investigation system prompt (STATUS/RECOMMENDATION contract), temperature 0.7,
10-iteration cap with final-round tool withholding, and canned healthy-Loki
tool results — so every trial is identical and variance is the model's.

**Motivation:** investigations #1880/#1884/#1885/#1889 completed with
`findings.response == ""` on gemma4:26b; `_extract_status("")` silently
defaulted the outcome to `monitoring`. #1885 was a node-not-ready alert.

## Baseline — how often does a model end the loop with an empty message?

10 trials/model against ubuntu-llm-01 (`empty_response_sim_results.jsonl`):

| model | empty finals | missing STATUS line | hit iteration cap | avg tool calls |
|---|---|---|---|---|
| gemma4:26b | **10/10** | 10/10 | 10/10 | 9.0 |
| qwen3.6:27b | 1/10 | 1/10 | 3/10 | 10.5 |
| glm-4.7-flash | 4/10 | 4/10 | 7/10 | 17.4 |

gemma4's shape: a tool call every round with zero accompanying text, then an
empty message when tools are withheld on the final round. "Cluster is healthy,
wrap up" is precisely the case it cannot verbalize unprompted. The failure
mode is not gemma-exclusive — retry-on-empty is a general safeguard, not a
model workaround.

## Nudge retry — does an explicit "answer NOW" user message recover it?

gemma4:26b, `--nudge-retries 2`:

| variant | empties | recovered by nudge | with STATUS line |
|---|---|---|---|
| tools withheld (`_nudge_notools.jsonl`) | 9/10 | **9/9** | 9/9 |
| tools re-offered (`_nudge_withtools.jsonl`) | 10/10 | **10/10** | 10/10 |
| production wording (`_nudge_prodwording.jsonl`) | 4/5 | **4/4** | 4/4 |

Every recovery succeeded on the **first** nudge attempt. Combined: 23/23.

## Resulting fix (agent/agent.py)

On an empty no-tool-calls final: append `EMPTY_RESPONSE_NUDGE` once and grant
one bonus round past `max_iterations`; if still empty, raise
`EmptyLLMResponseError` so `_chat_with_tools_with_fallback` rotates to the
next provider. An empty response is never again stored as findings.

## 2026-12-03: the final round says it is final (CFOP-841)

The fix above waits for the empty answer and then asks again. Production data
says how often that is: gemma4:26b needed the nudge on 79 of 222 tool loops in
a week. The cause is the forced final round itself, which withheld the tools
and said nothing. Two changes to `_chat_with_tools_inner`:

1. On Ollama, when the loop has already run, the forced final round carries
   `FINAL_ANSWER_NUDGE`. One-shot calls (triage, classifiers) are untouched.
2. A final answer that starts with a tool call written as text is handled as
   an empty one is: one nudge, then `EmptyLLMResponseError`. It used to be
   returned and stored as the findings.

Production prompt, 5 scenarios x 10:

| | gemma4:26b before | gemma4:26b after | muse-glimmer q4 before | muse-glimmer q4 after |
|---|---|---|---|---|
| First answer empty | 37/50 | **0/50** | 0/50 | 0/50 |
| First answer a tool call as text | 0/50 | 0/50 | 50/50 | **5/50** |
| Recovered by the one nudge | 37/37 | none needed | not nudged | 4/5 |
| Usable STATUS line | 50/50 | 50/50 | 0/50 | **49/50** |
| Status correct | 46/50 | 47/50 | 0/50 | 48/50 |
| Cites the deciding evidence | 44/50 | 49/50 | 2/50 | 44/50 |
| Mean seconds | 41.1 | 41.7 | 44.0 | 66.4 |

"After" for gemma4 is the `--final-nudge` run from CFOP-840; change 2 never
fired for it, so it was not re-run. Muse's one unrecovered trial would raise
in production and rotate the provider chain, where before it was stored as
`monitoring`. Files: `empty_response_sim_cfop840_*.jsonl`,
`empty_response_sim_cfop841_muse-glimmer-30b-q4.jsonl`.

The sim now runs the new loop by default; `--no-final-nudge` is the old one.

## Repro

```bash
# the July numbers above (the loop before CFOP-841)
python benchmarks/empty_response_sim.py --trials 10 --no-final-nudge
python benchmarks/empty_response_sim.py --models gemma4:26b --trials 10 --nudge-retries 2 --no-final-nudge
# the loop as it runs now
python benchmarks/empty_response_sim.py --models gemma4:26b --scenarios all --prompt production --trials 10 --nudge-retries 1
```
