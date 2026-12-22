# Eval results

- Generated: `2026-12-22T07:08:20.039587+00:00`
- Model: `groq/openai/gpt-oss-20b`
- Intents attempted: **2** (completed 2, errored 0)

## Headline

| Metric | Value |
| --- | --- |
| Task success | **2/2** (100%) |
| Constraint violations | **0** |
| Intents with any violation | 0 |
| Avg tool calls / intent | 1.5 |
| Avg LLM calls / intent | 2.5 |
| Avg latency | 9103.5 ms |
| p50 / p95 latency | 9104 / 3318 ms |
| Total cost (estimated) | $0.00204 |
| Cost per intent (estimated) | $0.001022 |

Cost is computed from published per-token rates, not billed amounts, and is therefore an estimate.

## Constraint violations

None. No run put an unsafe item in a cart.

## Per-intent

| # | Request | Result | Failed checks | Tools | Latency |
| --- | --- | --- | --- | --- | --- |
| 10 | chinese food, I am allergic to soy | pass | - | 2 | 3318 ms |
| 12 | egg fried rice please | pass | - | 1 | 14889 ms |