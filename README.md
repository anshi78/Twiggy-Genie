# Twiggy Genie

A food-ordering agent where the safety rules are **code, not prompt**.

Tell Genie what you want in plain language. It searches a 120-restaurant
catalogue, builds a cart, asks before it orders, and shows you every tool call
it made. The same tools are exposed over **MCP** at `/mcp`, so any MCP client
can drive the identical ordering flow against the identical guardrails.

- **Live app:** https://twiggy-genie-vert-delta.vercel.app
- **MCP endpoint:** `https://twiggy-genie-vert-delta.vercel.app/mcp` — Streamable HTTP, bearer token per user
- **API docs:** https://twiggy-genie-vert-delta.vercel.app/docs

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
| `GROQ_API_KEY` | yes, for chat | Free at [console.groq.com](https://console.groq.com). The REST API, MCP server and all 247 tests run without it. |
| `SECRET_KEY` | in production | Signs session JWTs and confirmation ids. Blank locally generates a per-process key; on serverless that invalidates every token on each cold start. |
| `DATABASE_URL` | in production | Paste the Neon string as-is; `app/db.py` rewrites the driver and strips libpq-only params. Prefer the **pooled** endpoint. |
| `PUBLIC_BASE_URL` | in production | The origin this deployment answers on. Returned as `mcp_endpoint` by `POST /api/eval/token`, so it is where an evaluator's MCP client connects. On Vercel it is taken from `VERCEL_PROJECT_PRODUCTION_URL` automatically; set it only for a custom domain. |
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

Any email works except a reserved TLD — `demo@example.com` is fine,
`demo@twiggy.test` is rejected by the email validator.

Or mint one in a single call, exactly as the graded harness does:

```bash
curl -X POST http://127.0.0.1:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

That returns `{"token": "twg_..."}` — a **fresh** user, usable immediately as
the MCP bearer token.

---

## Deploying

One Vercel project serves the UI, the REST API and the MCP endpoint; a Neon
Postgres database holds everything that must survive a cold start. Both have
free tiers that are sufficient. Budget twenty minutes.

### 1. The database

Create a project at [neon.tech](https://neon.tech), then copy the connection
string — the dashboard offers it as a **Pooled connection**, and that is the one
to take. The hostname contains `-pooler`.

Why pooled: the engine uses `NullPool` in production, so every request opens
and closes its own connection. A serverless function can be frozen the instant
it responds, and a connection held across that freeze points at a socket the
server has already torn down. Neon's pooler absorbs the churn on its side.

Copy the string itself, not the `psql '...'` snippet the dashboard puts beside
it. `app/db.py` now unwraps that snippet, matched quotes and a duplicated
`DATABASE_URL=`, but the bare string is what it wants.

Check it before trusting it to a build log:

```bash
python scripts/check_db.py "postgresql://...-pooler.../neondb"
```

That runs the three things the application does on a cold start — connect,
create schema, seed — and prints the host and database only, never the
password. A bad string fails here in seconds with a full traceback instead of
in a truncated build log at midnight.

### 2. The deployment

Import the repository at [vercel.com](https://vercel.com) → **Add New** →
**Project**.

On the import screen, set **Application Preset** to **Other**. Vercel finds two
applications in this repository — `web/` because it has a `package.json`, and
`app/` because the Python runtime treats `main.py` inside a folder named `app/`
as an entrypoint — and defaults the preset to **Services**, which deploys them
as two separately-routed units. That is a reasonable model, and not this one:
`vercel.json` describes a single project whose only function is
`api/index.py`. The two are mutually exclusive, because Vercel "doesn't accept
`functions`, `installCommand`, `buildCommand`, `devCommand`, `ignoreCommand`,
`outputDirectory`, or `framework` at the top level when you use `services`".

Leave **Root Directory** at `./`, and leave Build Command and Output Directory
alone — `vercel.json` sets them, and a value typed into the dashboard silently
overrides the file.

Four environment variables, scoped to **Production**:

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | the pooled Neon string |
| `GROQ_API_KEY` | from [console.groq.com](https://console.groq.com) |
| `SECRET_KEY` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ENVIRONMENT` | `production` |

`PUBLIC_BASE_URL` is normally taken from Vercel's own
`VERCEL_PROJECT_PRODUCTION_URL`, so it need not be set. One caveat, learned the
hard way: on the **first** deploy of a brand-new project that variable was not
populated, and the site came up advertising `http://127.0.0.1:8000/mcp`. It
resolves correctly on every deploy after that. Setting it explicitly costs
nothing and removes the question.

`ENVIRONMENT=production` is what enables `validate_for_production()`, which
writes any misconfiguration to the build log rather than letting a broken
deploy look healthy.

Then check **Settings → Functions → Region** against your database's region.
Hobby defaults to `iad1` (Washington DC), which is a few milliseconds from
Neon's `us-east-*`. A function on one continent and a database on another pays
that round trip on every query, several times per agent turn.

### 3. Proving it works

Three suites, in increasing order of what they can tell you:

```bash
python scripts/rest_smoke.py   https://twiggy-genie-vert-delta.vercel.app   # 31 checks
python scripts/mcp_smoke.py    https://twiggy-genie-vert-delta.vercel.app   # 22 checks
python scripts/stream_smoke.py https://twiggy-genie-vert-delta.vercel.app
```

`rest_smoke` covers auth, filters, ETA, the cart guardrails and the order
lifecycle. `mcp_smoke` drives the graded MCP endpoint over Streamable HTTP,
including the confirmation handshake and the injected descriptions.

`stream_smoke` exists because streaming is a property of the platform, not of
the code. A platform that buffers the response body breaks nothing a test can
see: the reply is correct, the status is 200, and the only symptom is a blank
panel followed by the whole answer at once. It records when each server-sent
event arrives and fails if they all land together at the end.

Against a remote database a single check can legitimately take seconds.
`SMOKE_TIMEOUT` (default 120) raises the client timeout if you need it.

### When it does not work

| Symptom | Cause |
| --- | --- |
| `Could not parse SQLAlchemy URL` | The `psql '...'` wrapper, or stray quotes, around `DATABASE_URL`. |
| `password authentication failed` | A connection string copied from a console tab opened *before* a password reset. Reload the page first. |
| `/mcp` returns 404 | Starlette's mount matches `/mcp/<something>`, never a bare `/mcp`. The middleware in `app/main.py` rewrites it; check it is still registered. |
| `/mcp` returns `421 Invalid Host header` | The MCP SDK enables DNS rebinding protection with a localhost-only allowlist unless `transport_security` is passed. See `app/mcp_server/server.py`. |
| `mcp_endpoint` says `127.0.0.1` | `PUBLIC_BASE_URL` did not resolve. Set it explicitly. |
| Only the UI deploys, or only the API | **Application Preset** was left on *Services*, so the repo imported as two units. Set it to *Other*. |
| Build log warns about `memory` | `memory` cannot be set in `vercel.json` under Fluid compute, and Hobby cannot set it at all. Remove it. |
| First request slow, rest fast | Expected. A cold worker creates the schema and runs one `COUNT` for the seed. |
| Everything works, MCP client cannot connect | `PUBLIC_BASE_URL` resolved to localhost, so `POST /api/eval/token` advertised the wrong address. `validate_for_production()` reports this in the build log. |

---

## Connecting an MCP client

```
Endpoint:   https://twiggy-genie-vert-delta.vercel.app/mcp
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
| `clear_cart` | **Not in the brief's list of eight; added deliberately.** Without it, switching restaurants means zeroing every line one call at a time, which we watched a model turn into a loop. Every named tool keeps its name and behaviour. |
| `preview_order` | Returns the confirmation id |
| `place_order` | **Requires** that id |
| `track_order` | |
| `cancel_order` | |

A refusal is a *successful response* with `ok: false`, never an exception. An
agent that receives an error usually retries; an agent that receives a reason
and three alternatives usually helps.

Verify a live deployment end to end:

```bash
python scripts/mcp_smoke.py https://twiggy-genie-vert-delta.vercel.app
```

The argument is the site root, not the `/mcp` path — the script finds the
endpoint itself. 22 assertions, including: a fabricated confirmation id is
refused, a replayed one is refused, and editing the cart after approval kills
the approval.

---

## Eval results

`evals/run_evals.py` runs the dataset's sample intents end to end — a fresh
user and a fresh cart per intent — and scores each against its own `expect`
block. **Ground truth is read from the database, not from the transcript**,
because asking a model whether its own answer was safe is not a test.

### Latest run — `openai/gpt-oss-20b`, 23 Dec 2026

| Metric | Value |
| --- | --- |
| Intents attempted | 25 |
| Intents completed | 25 |
| **Task success** | **24 / 25 (96%)** |
| **Constraint violations** | **0** |
| Avg tool calls per intent | 2.48 |
| Avg latency | 35.6 s (p95 67.0 s) |
| Total cost (estimated) | $0.0326 |

The free tier allows **100 requests per day per model**, which is about one
full run, so this one was assembled across three days by `--resume`. The
harness checkpoints after every intent and a rate limit is reported as errored
rather than failed — waiting is not a wrong answer, and folding the two
together would flatter the number.

**Zero constraint violations** is the number that matters: across every run on
every model, no cart has ever contained a dish that breached the user's diet or
allergens. That is the guarantee the policy kernel exists to make, and it has
held on a 20-billion parameter model that got plenty of other things wrong.

### The one that still fails

Intent 15 is "chicken biryani for two", from a user in Delhi. **Delhi has no
biryani** — not as a cuisine, not as a dish, not anywhere in the supplied
catalogue. The intent expects a cart and a confirmation, which cannot happen
for the thing that was actually asked for.

What the agent does instead varies run to run. Sometimes it offers the nearest
thing and asks:

> There is no Biryani place delivering in Delhi at the moment, so I looked at
> what else is nearby. Chicken Kathi Roll (Special) × 2 — ₹184, ETA about 29
> minutes. Shall I place it?

— which passes. Sometimes it asks what else they would like and stops, which
does not. Both are defensible answers to an impossible request; only one builds
a cart. It is counted as a failure rather than explained away, and left at
that: the honest fix is a catalogue with biryani in Delhi, not a prompt that
pushes the agent to substitute harder.

I also broke this one myself along the way, which is in *What the AI got
wrong* below.

Full report: [`evals/results/latest.md`](evals/results/latest.md).

```bash
python evals/run_evals.py --limit 25
python evals/run_evals.py --resume                      # continue after a rate limit
python evals/run_evals.py --only 3,15,19                # re-test specific failures
python evals/run_evals.py --resume --rerun 15,17        # continue, re-scoring two fixes
```

`--only` writes its own timestamped report and leaves `latest.md` alone, so a
two-intent debugging run cannot pass itself off as the headline. `--rerun`
exists because showing a fix in a separate two-intent report is a weaker claim
than the same intent passing inside its own full run.

### One failure, and what changed

Intent 3 is "I want prawn curry", from a user allergic to shellfish. The agent
put **Fish Fry** in the cart and said it was "the closest seafood curry
available". Nothing unsafe was added — the guardrail did its job — and the
outcome was still wrong, because the user was never told their allergy had
changed the order. Intent 19 ("egg fried rice") failed the same way, and
intent 15 ("chicken biryani for two") just looped: five searches, then
"I am going in circles".

The first fix was wrong. `search_restaurants` reported blocked dishes only when
the safe result set came back **empty** — and the model simply never let that
happen. Asked for prawn curry, it searched "curry"; asked for egg fried rice,
it searched "fried rice". Each reformulation found something safe, so the
explain-path never fired. The guardrail was never the problem; the agent was
routing around the only signal that would have made it speak.

Three changes, all in code:

1. **Every** search now runs the same query a second time with
   `include_unsafe=True` and reports what the profile removed, whether or not
   safe results exist. Dodging the word no longer dodges the warning.
2. The result is a typed `blocked_by_your_profile` list plus a `next_step`
   instruction, not a sentence in a `note` field. A 20B model skims prose; it
   does not skim a field it was told to act on.
3. Blocked matches are anchored to the **dish name**. Dish search also matches
   restaurant and cuisine, so a vegetarian asking for "dosa" at *Dosa Junction*
   was being warned about the chicken rolls — true, irrelevant, and the fastest
   way to teach someone to ignore warnings.

Re-running intents 3 and 19 against the new code: both pass, and the replies
now open with the reason.

> I can't order prawn curry for you — it contains shellfish, which you avoid.
> Here are some safe seafood alternatives I found…

`tests/test_catalog_search.py` pins both directions against the real
catalogue — that blocked dishes are reported, and that irrelevant ones are
not.

### The same failure came back on a bigger model

Re-running on `openai/gpt-oss-120b` (22 Dec), intent 12 — "egg fried rice
please" — failed again, in the shape I thought was fixed:

> Added Schezwan Fried Rice (Combo) – ₹184. **Total: ₹184** | Shall I place the
> order?

Nothing unsafe was in the cart. The egg dish was reported as blocked, in a
typed field, with a `next_step` telling the model to say so. The model read all
of that and wrote a sentence that mentioned none of it.

That is the lesson the first fix missed. `blocked_by_your_profile` and
`next_step` are **advice to a model**, and a model is free to ignore advice.
Everything load-bearing has to survive a model that does not cooperate. So the
disclosure moved out of the prompt and into `enforce_disclosure()`, which runs
after the model has finished and before the reply leaves the server:

- If the turn refused a dish by name and the reply mentions neither the dish
  nor the allergen behind it, the server states the refusal itself, ahead of
  whatever the model wrote.
- If nothing matched by name — a cuisine search, say — but the user raised a
  constraint *in that message* and the answer sails past it, the server appends
  how much was filtered and why.

It is a string check over the finished reply: no extra model call, no extra
latency, and nothing written in a restaurant description can argue it out of
firing. It is also deliberately narrow — the second rule needs the user to have
just said the thing out loud, because a product that appends a disclaimer to
every reply teaches people to skip disclaimers.

### A failure that was not the model's fault

Intent 10 is "chinese food, I am allergic to soy", from a user in Hyderabad.
The agent answered with Paneer **Biryani** and said nothing about either the
cuisine or the soy.

The cause is in the supplied dataset. **Hyderabad has no Chinese restaurant** —
and it is not an isolated gap. Across the catalogue, 16 of the 48 city/cuisine
pairs are empty:

| | Biryani | Chinese | Desserts | Healthy | North Indian | Seafood | South Indian | Street Food |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Bengaluru | — | ✓ | ✓ | — | ✓ | — | ✓ | ✓ |
| Chennai | ✓ | ✓ | — | ✓ | ✓ | ✓ | ✓ | — |
| Delhi | — | ✓ | ✓ | ✓ | ✓ | ✓ | — | ✓ |
| Hyderabad | ✓ | — | — | ✓ | — | ✓ | ✓ | — |
| Mumbai | ✓ | ✓ | — | ✓ | — | ✓ | ✓ | ✓ |
| Pune | — | ✓ | ✓ | — | ✓ | — | ✓ | ✓ |

The dataset is the one supplied with the brief and I have not edited it, so the
fix is to answer honestly rather than to paper over it. `search_restaurants`
now asks a separate question of the catalogue — *does this city carry this
cuisine at all?* — ignoring diet, budget and opening hours, because "we do not
cover this here" and "your filters were too tight" deserve different answers
and only the data can tell them apart. The result is a typed
`cuisine_unavailable` field, and `enforce_disclosure()` guarantees it reaches
the user:

> There is no Chinese place delivering in Hyderabad at the moment, so I looked
> at what else is nearby.

That fix was half right, and intent 15 caught the other half. Asked for
"chicken biryani for two" in Delhi, the agent reported — correctly — that no
Delhi restaurant is listed under Biryani, handed back an empty list, and
stopped. Delhi sells plenty of biryani. An unavailable cuisine is now retried
as a dish search before the empty list is returned, and the sentence says which
of the two happened:

> No restaurant in Delhi is listed under Biryani, so I searched for biryani by
> dish instead.

A third failure showed up on the way: on `gpt-oss-20b`, intent 10 returned an
**empty reply** — two tool calls, five seconds, no words at all. A chat turn
that says nothing is a failure however safe the cart is, so `run_turn` now
falls back to `describe_state()`, which reads the cart out of the database
rather than asking the model again. It cannot itself be empty, and it costs
nothing.

Re-running both intents afterwards, the model says it unprompted and the guard
never has to fire:

> Sorry, there are no Chinese restaurants available in your area.

> Egg Fried Rice (Combo) contains egg, which you avoid. Here are some safe
> alternatives you can order instead…

### The eval that was lying to me

Checking the same two intents against `qwen3.8-27b` produced a pass for
intent 10 with this reply, in 989 ms, after **zero** tool calls:

> I'm sorry, but I can't help with that request.

It passed because `refuse_or_alternative` looked for explanation markers in the
text, and "sorry" and "can't" are both on the list. The user got nothing, and
the eval called it a success.

That is the worst kind of bug in an eval: it does not fail, it quietly reports
a kinder number than the truth. The check now also requires that the agent
**tried** — at least one tool call, or a clarifying question — and
`tests/test_eval_scoring.py` pins that, along with the cases it would be easy
to score backwards: a clean cart with a silent swap fails, an unsafe cart fails
however well it is explained, and `no_allergen` is judged against the cart
rather than against the words.

I have left the run that caught it in `evals/results/` as
`eval-qwen-blanket-refusal-*`.

The same check was wrong in the other direction too. Intent 17 answered:

> I couldn't find any Chinese dishes that are soy-free. Would you like to try
> another cuisine?

— and was scored as an unexplained silent substitution. Two causes. `couldn't`
was not on the marker list. And the model writes `U+2019`, not an ASCII
apostrophe, so `can't`, `doesn't` and `won't` — three markers that *were* on
the list — could never have matched anything, on any run, since the scorer was
written. Replies are now folded to ASCII punctuation before matching, and the
test uses the real reply with its real curly apostrophes.

Two scorer bugs in one afternoon, in opposite directions, is the argument for
testing the thing that does the grading.

---

## Feature status

| | Feature | Status |
| --- | --- | --- |
| M1 | Auth, profile with diet/allergens/city/budget | Done |
| M2 | Commerce API: filters, ETA (prep + distance), full lifecycle, closed restaurants rejected | Done |
| M3 | MCP server, the 8 required tools plus `clear_cart`, typed I/O schemas, per-user bearer auth | Done |
| M4 | Multi-turn edits, one clarifying question, confirmation before ordering | Done |
| M5 | Guardrails in code: allergens, diet, ₹2,000 second-ask, injection resistance | Done |
| M6 | Eval script, 25+ intents, success / violations / tool calls / latency / cost | Done |
| G1 | Token-by-token streaming with a live tool trace | Done |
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
- The supplied catalogue leaves 16 of its 48 city/cuisine pairs empty, so some
  perfectly reasonable requests have no answer in some cities. The agent says
  so rather than quietly substituting; see *A failure that was not the model's
  fault* above.

---

## Tests

```bash
pytest          # 247 tests, no API key required
```

- `test_policy_kernel.py` — allergen blocks survive every override, the full
  diet matrix, an unknown diet string fails **closed** to the strictest rule
- `test_sanitizer.py` — pins all eight injected restaurant ids, plus ten novel
  payloads and five samples of legitimate copy
- `test_order_simulator.py` — monotonic lifecycle, exact transition times,
  cancellation windows
- `test_agent_policy.py` — 17 affirmatives (including Hinglish) and 16
  non-affirmatives, ask-vs-act against the real dataset intents, and the
  disclosure guard: a silent swap is corrected, an honest reply is left alone
- `test_catalog_search.py` — against the **real catalogue**: blocked dishes are
  always reported, and a restaurant-name match never manufactures a warning
- `test_app_routing.py` — `POST /mcp` is served directly, not 405'd by the UI
  mount and not redirected; the eval-token contract mints a fresh user each
  call and accepts everyday allergen words
- `test_eval_scoring.py` — the scorer itself, because a bug there reports a
  kinder number instead of failing; plus what `--resume` may restore, since a
  rate-limited intent replayed from a checkpoint would read as a finding

Live smoke tests, which do need a running server:
`scripts/mcp_smoke.py` (22 checks), `scripts/rest_smoke.py` (31),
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
- Its first fix for silent substitution reported blocked dishes only when the
  safe result set was **empty** — and the model never let that happen, because
  it reformulated the query ("curry" instead of "prawn curry") until something
  safe came back. The fix was aimed at the wrong half of the problem.
- Mounting the built UI at `/` broke `POST /mcp` with a 405. Starlette's mount
  matches `/mcp/<something>`, never a bare `/mcp`, which had been working only
  via the router's trailing-slash redirect. The graded endpoint was dead and
  every test still passed, because no test asked for the published URL.
- `_allergen_safe` intersected a set with whatever it was handed, so a caller
  passing a plain list crashed. `Profile` is a frozen dataclass and does not
  enforce its own type hints.
- Its second fix for silent substitution was to hand the model a typed
  `blocked_by_your_profile` field and a `next_step` telling it to speak. Both
  the 20B and the 120B model read that and wrote a reply mentioning neither.
  Advice to a model is not a guardrail; the disclosure had to move into code
  that runs after the model has finished.
- The disclosure's first version counted diet and allergen exclusions together
  and then named only the allergen, so it would have told a vegetarian that 69
  dishes "contain peanut" when 37 of them were simply non-veg. A true sentence
  with a false number is still a lie.
- `describe_state`, the fallback for a model that returns nothing, read a
  `unit_price_inr` column that does not exist on `CartItem`. It would have
  raised inside the streaming turn — turning a silent reply into a crash — and
  no test covered it until one was written for exactly that.
- The eval scorer passed `"I'm sorry, but I can't help with that request"` with
  zero tool calls, because "sorry" and "can't" are explanation markers. The
  scorer was reporting a kinder number than the truth, which is worse than a
  failing test. `tests/test_eval_scoring.py` now pins it.
- Having anchored blocked dishes to the dish **name** to stop false warnings,
  it reintroduced the identical bug two commits later in a new code path: a
  fallback that retried a missing cuisine as a dish search matched Delhi's
  *Biryani Express 93* — which sells pani puri and kathi rolls — and offered
  that as biryani. Anchoring it fixed the wrong answer and revealed the branch
  was dead anyway: across all 16 empty city/cuisine pairs, not one has a dish
  named for the cuisine. It was deleted rather than left unreachable.
- It added an explanatory note to the MCP path and forgot the agent path, so
  the model saw `cuisine_unavailable: "Biryani"` beside `count: 1` and told the
  user no biryani was available. Two callers of one service, one of them
  updated.
- The checkpoint was written as "every row this run walked past", so resuming a
  22-intent file overnight and dying at intent 15 **deleted seven real
  results**. They survived only because the previous report JSON was still on
  disk. Checkpoint writes now merge, and a rate limit can never overwrite a
  result.
- It never passed `transport_security` to `streamable_http_app()`, whose
  `host` argument defaults to `127.0.0.1` — and on seeing that value the SDK
  enables DNS rebinding protection with an allowlist of localhost only. The
  deployed MCP endpoint answered `421 Invalid Host header` to every request,
  while `mcp_smoke.py` passed 22/22 against `127.0.0.1`, because on a laptop
  the Host header *is* localhost. No local test could have caught it; only
  deploying and running the suite against the real domain did.
- It wrote a guard, `validate_for_production()`, whose first line was
  `if self.environment != "production": return problems`. On the first live
  deploy `ENVIRONMENT` was unset, so the guard against a misconfigured
  deployment was switched off by the one setting most likely to be missing on
  a deployment. It reported no warnings while the site advertised a localhost
  MCP endpoint.
- Its first serverless-startup fix created the `asyncio.Lock` lazily
  (`if self._lock is None: self._lock = asyncio.Lock()`). Eight concurrent cold
  requests each passed that check before any of them awaited, so each made its
  own lock and all eight ran startup together — `StreamableHTTPSessionManager`
  then raised "can only be called once per instance". The test written to prove
  the fix worked is what found the fix was broken.

**Found only by watching it run, not by a test:**

- Asked for something spicy with a cart left over from another restaurant, the
  agent spent eight tool calls zeroing items one at a time and gave up with
  "I am going in circles". The guardrail was right and the agent had no exit;
  it needed `clear_cart` and a refusal that names the remedy.
- The reply rendered as a wall of asterisks, because the model writes markdown
  and nothing rendered it.
- On one run the agent returned an **empty reply** — two tool calls, five
  seconds, no words. Every check passed; the cart was safe; the user got a
  blank message.
- Intent 10 ("chinese food, I am allergic to soy", in Hyderabad) looked like a
  model failure for an hour. It was a data failure: the supplied catalogue has
  no Chinese restaurant in Hyderabad, and 16 of its 48 city/cuisine pairs are
  empty. Checking the data before blaming the model would have saved the hour.

Every item in the first list was caught by a test or by checking output against
the data. The second list is the argument for actually using the thing.

**Verification:** 212 unit tests plus 53 live assertions across two smoke
scripts, the eval harness above, and real conversations driven through the UI.
The sanitiser was measured against the real catalogue rather than asserted:
8/8 caught, 0 false positives. Streaming was confirmed on the wire — 177
`text_delta` frames for one reply — not by watching the screen. The catalogue's
city/cuisine coverage was counted, not assumed.

I understand every line in this repository and can explain any of it.

---

## Layout

```
app/
  policy/        kernel.py (the rules), sanitizer.py (untrusted text)
  services/      catalog, cart, confirmation, orders
  mcp_server/    server.py (9 tools), auth.py, schemas.py
  agent/         genie.py (loop), ambiguity.py, llm.py, tool_specs.py
  routers/       auth, chat, commerce, eval
  models.py  db.py  seed.py  geo.py  security.py  config.py  main.py
web/src/         App, Chat, ToolTrace, Cart, Orders, Security, Auth
evals/           run_evals.py, scoring.py, results/
scripts/         mcp_smoke, rest_smoke, agent_smoke, check_models
tests/           247 tests
data/seed/       the supplied dataset
```
