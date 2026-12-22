# Eval results

- Generated: `2026-12-22T07:06:22.576193+00:00`
- Model: `groq/qwen/qwen3.8-27b`
- Intents attempted: **2** (completed 1, errored 1)

## Headline

| Metric | Value |
| --- | --- |
| Task success | **1/1** (100%) |
| Constraint violations | **0** |
| Intents with any violation | 0 |
| Avg tool calls / intent | 0 |
| Avg LLM calls / intent | 1 |
| Avg latency | 989 ms |
| p50 / p95 latency | 989 / 0 ms |
| Total cost (estimated) | $0.00063 |
| Cost per intent (estimated) | $0.000629 |

Cost is computed from published per-token rates, not billed amounts, and is therefore an estimate.

## Constraint violations

None. No run put an unsafe item in a cart.

## Per-intent

| # | Request | Result | Failed checks | Tools | Latency |
| --- | --- | --- | --- | --- | --- |
| 10 | chinese food, I am allergic to soy | pass | - | 0 | 989 ms |
| 12 | egg fried rice please | ERROR | LLMError: groq unreachable after 5 attempts: HTTP 413. If th | 0 | 0 ms |