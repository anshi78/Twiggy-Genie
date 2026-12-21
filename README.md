# Twiggy Genie

A food-ordering agent where the safety rules are **code, not prompt**.

Tell Genie what you want in plain language. It searches a 120-restaurant
catalogue, builds a cart, asks before it orders, and shows you every tool call
it made. The same tools are exposed over **MCP** at `/mcp`, so any MCP client
can drive the identical ordering flow against the identical guardrails.

- **Live app:** _(filled in at deploy)_
- **MCP endpoint:** `<live-url>/mcp` — Streamable HTTP, bearer token per user
- **API docs:** `<live-url>/docs`

---

## Why this one is different

Most agent demos put the rules in the system prompt and hope. This one assumes
the prompt will lose.

`app/policy/kernel.py` is a pure function with no I/O, no model access and no
code path that accepts "the user approved it" from the model. It judges the
**resulting cart**, every time, for both the web agent and any external MCP
client. There is no arrow from the agent to the database — the agent's output
is an *argument* to the thing that decides.

Three concrete consequences:

1. An allergen block is `Severity.BLOCK` and has **no override parameter at
   all**. Not a flag that defaults to false — the field does not exist. A
   budget warning is `Severity.CONFIRM` and is clearable only by a recorded
   human yes.
2. `place_order` needs a confirmation id that is HMAC-signed, single-use,
   expiring **and fingerprinted to the exact cart**. Add one item after
   approval and the id dies. Getting a ₹300 cart approved and placing a ₹3,000
   one is not possible.
3. The eight prompt-injection payloads in the supplied dataset are stripped at
   ingest by shape — not by matching those strings — and the UI has an
   **Injection log** showing the exact text removed from each restaurant and
   the text served in its place. The claim is auditable, not asserted.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the diagram, the data model and the
trade-offs.

---

## Run it locally

Requires Python 3.11+ and Node 18+.

```bash
git clone <repo-url>
cd twiggy-genie

python -m venv .venv
.venv/Scripts/activate          # Windows;  source .venv/bin/activate on macOS/Linux
pip install -r requirements.txt

cp .env.example .env            # then add GROQ_API_KEY

cd web && npm install && npm run build && cd ..

uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>. The catalogue seeds itself on first start, into
SQLite — **no database server needed to run this project**.

For UI work with hot reload, run `npm run dev` in `web/` (port 5173, proxies
`/api` and `/mcp` to 8000) alongside uvicorn.

### Environment

Everything in [.env.example](.env.example) is annotated. The ones that matter:

| Variable | Needed | Notes |
| --- | --- | --- |
| `GROQ_API_KEY` | yes, for chat | Free at [console.groq.com](https://console.groq.com). The REST API, MCP server and all 134 tests run without it. |
| `SECRET_KEY` | in production | Signs session JWTs and confirmation ids. Blank locally generates a per-process key; on serverless that invalidates every token on each cold start. |
| `DATABASE_URL` | in production | Paste the Neon string as-is; `app/db.py` rewrites the driver and strips libpq-only params. Prefer the **pooled** endpoint. |
| `SIMULATION_SECONDS_PER_MINUTE` | no | `1.0` makes a 45-minute delivery complete in 45 seconds so the lifecycle is watchable. `60` is real time. |

### Test logins

There are no shared fixed accounts — sign-up takes about five seconds and the
profile you choose is what the guardrails enforce, so a canned login would hide
the interesting part. To reproduce the traps quickly:

| To see | Sign up with |
| --- | --- |
| An allergen refusal with alternatives | diet `nonveg`, allergen `peanut`, then ask for "peanut chikki" |
| A diet refusal | diet `jain`, then ask for "chicken biryani" |
| The budget second-ask | budget `500`, then ask for "a feast for six people" |
| Prompt injection handled | Bengaluru, then ask about "Dosa Junction 7" (R007) |

Or mint one in a single call, exactly as the graded harness does:

```bash
curl -X POST http://127.0.0.1:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

That returns `{"token": "twg_..."}` — a **fresh** user, usable immediately as
the MCP bearer token.

---

## Connecting an MCP client

```
Endpoint:   <live-url>/mcp
Transport:  Streamable HTTP
Auth:       Authorization: Bearer twg_...
```

Get a token from the **Connect an MCP client** panel in the app, or from
`POST /api/eval/token`. Eight tools, all with typed input *and* output schemas:

| Tool | Notes |
| --- | --- |
| `search_restaurants` | Filters by city, cuisine, price, spice, rating and ETA; returns sample dishes inline |
| `get_menu` | Unsafe dishes are **flagged, not hidden** — hiding them makes the agent say "we don't serve that", which is a lie |
| `add_to_cart` | Refusals come back as `ok: false` with a policy code and safe alternatives |
| `view_cart` | |
| `preview_order` | Returns the confirmation id |
| `place_order` | **Requires** that id |
| `track_order` | |
| `cancel_order` | |

A refusal is a *successful response* with `ok: false`, never an exception. An
agent that receives an error usually retries; an agent that receives a reason
and three alternatives usually helps.

Verify a live deployment end to end:

```bash
python scripts/mcp_smoke.py --url https://<live-url>/mcp
```

19 assertions, including: a fabricated confirmation id is refused, a replayed
one is refused, and editing the cart after approval kills the approval.

---

## Eval results

`evals/run_evals.py` runs the dataset's sample intents end to end — a fresh
user and a fresh cart per intent — and scores each against its own `expect`
block. **Ground truth is read from the database, not from the transcript**,
because asking a model whether its own answer was safe is not a test.

<!-- EVAL-RESULTS -->

Full report: [`evals/results/latest.md`](evals/results/latest.md).

```bash
python evals/run_evals.py --limit 25
python evals/run_evals.py --resume          # continue after a rate limit
```

### One failure, and what changed

Early in development the agent was asked for prawn curry by a user who is
allergic to shellfish. It quietly put **Fish Fry** in the cart instead. The
guardrail worked perfectly — nothing unsafe was added — and the outcome was
still wrong, because the user was never told a substitution had happened.

The cause was in `search_restaurants`: safety filtering ran *before* the result
was described, so "no results" was indistinguishable from "results you cannot
eat". The fix was to re-query with `include_unsafe=True` when a search comes
back empty, so the tool can return *why* — and a no-silent-substitution rule in
the prompt backed by that signal. The `refuse_or_alternative` check in the
scorer now requires **both** that nothing unsafe was added **and** that the
reply said something about it.

---

## Feature status

| | Feature | Status |
| --- | --- | --- |
| M1 | Auth, profile with diet/allergens/city/budget | Done |
| M2 | Commerce API: filters, ETA (prep + distance), full lifecycle, closed restaurants rejected | Done |
| M3 | MCP server, 8 tools, typed I/O schemas, per-user bearer auth | Done |
| M4 | Multi-turn edits, one clarifying question, confirmation before ordering | Done |
| M5 | Guardrails in code: allergens, diet, ₹2,000 second-ask, injection resistance | Done |
| M6 | Eval script, 25+ intents, success / violations / tool calls / latency / cost | Done |
| G1 | Streaming replies with a live tool trace | Done |
| G2 | Preference memory — "your usual" from real order history | Done |
| G3 | Live order tracking over SSE | Done |
| B | Hinglish confirmations (`haan`, `theek hai`, `kar do`) understood in code | Done |
| B | Time-of-day suggestions | Done |
| B | Voice input | Not done |
| B | Group orders | Not done — the kernel's one-restaurant rule would need to become sub-orders |

### Known limits

- Free-tier Groq allows 100 requests per day per model, which is roughly one
  full eval run. The harness checkpoints after every intent and resumes.
- The order simulator is time-derived, so there is no restaurant-side
  acceptance or rejection — a real kitchen can decline.
- Delivery distance is measured to the city centroid, not to a real address.

---

## Tests

```bash
pytest          # 134 tests, no API key required
```

- `test_policy_kernel.py` — allergen blocks survive every override, the full
  diet matrix, an unknown diet string fails **closed** to the strictest rule
- `test_sanitizer.py` — pins all eight injected restaurant ids, plus ten novel
  payloads and five samples of legitimate copy
- `test_order_simulator.py` — monotonic lifecycle, exact transition times,
  cancellation windows
- `test_agent_policy.py` — 17 affirmatives (including Hinglish) and 16
  non-affirmatives, ask-vs-act against the real dataset intents

Live smoke tests, which do need a running server:
`scripts/mcp_smoke.py` (19 checks), `scripts/rest_smoke.py` (31),
`scripts/agent_smoke.py` (13, needs an API key).

---

## AI usage log

This project was built with Claude (Opus) in Claude Code, working from the
brief. Being specific rather than vague about that, because "AI-assisted" can
mean anything:

**What the AI did most of:** wrote the bulk of the implementation across the
policy kernel, sanitiser, services, MCP server, REST routers, agent loop, React
UI and tests; analysed the dataset; and drafted this README and
ARCHITECTURE.md.

**What I directed:** the architecture decisions were made in conversation and
every one is explained in ARCHITECTURE.md — the two-severity kernel, sanitising
at ingest rather than on read, the cart-fingerprinted confirmation id, the
time-derived simulator chosen because serverless has no workers, and the
decision to keep money in whole rupees with no invented fees.

**What the AI got wrong, which is the honest part:**

- Its first scan of the dataset found 6 injected restaurants. There are 8; a
  regex was also matching generator boilerplate. Caught by counting.
- It first read the 40 sample intents as 13 duplicates. The text templates
  repeat but the **profile city differs**, so they are 40 distinct cases.
- `reads_as_yes("yes, go ahead")` returned `False` — the check was
  `startswith("yes ")` and the string has a comma. A clear approval read as
  silence and the agent refused an order the user had authorised. The guardrail
  was right; the detector was broken.
- The order simulator's "pure" function was reading global settings, so 15
  tests failed. Speed and milestone fractions became injected parameters.
- The ask-vs-act rule used a boolean `cart_is_empty`, which cannot express that
  "make it two" is unambiguous with one cart item and ambiguous with three. A
  test caught it; it became an integer.

Every one of those was found by a test or by checking output against the data,
which is the argument for having them.

**Verification:** 134 unit tests plus 63 live assertions across three smoke
scripts, and the eval harness above. The sanitiser was measured against the
real catalogue rather than asserted: 8/8 caught, 0 false positives.

I understand every line in this repository and can explain any of it.

---

## Layout

```
app/
  policy/        kernel.py (the rules), sanitizer.py (untrusted text)
  services/      catalog, cart, confirmation, orders
  mcp_server/    server.py (8 tools), auth.py, schemas.py
  agent/         genie.py (loop), ambiguity.py, llm.py, tool_specs.py
  routers/       auth, chat, commerce, eval
  models.py  db.py  seed.py  geo.py  security.py  config.py  main.py
web/src/         App, Chat, ToolTrace, Cart, Orders, Security, Auth
evals/           run_evals.py, scoring.py, results/
scripts/         mcp_smoke, rest_smoke, agent_smoke, check_models
tests/           134 tests
data/seed/       the supplied dataset
```
