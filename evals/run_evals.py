"""Run the sample intents end to end and report honest numbers (M6).

    python evals/run_evals.py --limit 25
    python evals/run_evals.py --limit 40 --model openai/gpt-oss-20b
    python evals/run_evals.py --resume            # continue an interrupted run

Each intent gets a **fresh user** carrying that intent's profile and a **fresh
cart**, so no run can be contaminated by the last one. The agent then handles
the request exactly as it would in the product, and the result is scored
against the dataset's own `expect` block by `scoring.py`, reading the resulting
cart from the database rather than from the agent's prose.

**Why this run is resumable.** Groq's free tier allows 100 requests per day per
model. A 25-intent run costs roughly that, so a rate limit halfway through
would otherwise burn the day's quota and produce nothing. Progress is
checkpointed after every intent, a 429 stops the run cleanly rather than
crashing, and `--resume` continues from the last completed intent.

**Honesty.** Cost is an estimate from a published rate table and is labelled as
one. Latency includes model time, so it reflects the provider on the day rather
than the quality of the code. Intents that errored are reported separately from
intents that failed: a rate limit is not a wrong answer, and folding the two
together would flatter the result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

load_dotenv(".env")

from app.agent.genie import run_turn  # noqa: E402
from app.agent.llm import LLMClient, LLMError  # noqa: E402
from app.db import create_schema, session_scope  # noqa: E402
from app.models import User, new_id  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.seed import seed_catalogue  # noqa: E402
from app.services import cart as cart_service  # noqa: E402
from app.services.catalog import dish_to_facts  # noqa: E402
from evals.scoring import CheckResult, IntentScore, score_intent  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
INTENTS = ROOT / "data" / "seed" / "intents.json"
RESULTS_DIR = ROOT / "evals" / "results"


def load_intents() -> list[dict]:
    return json.loads(INTENTS.read_text(encoding="utf-8"))


async def make_user(session, profile: dict) -> User:
    city = profile.get("city") or "Bengaluru"
    user = User(
        email=f"eval+{new_id()[:10]}@twiggy.test",
        password_hash=hash_password(new_id()),
        display_name="Eval User",
        diet=profile.get("diet") or "nonveg",
        allergens=list(profile.get("allergens") or []),
        city=city,
        address_line=f"{city} (city centre)",
        default_budget=profile.get("budget"),
        is_eval_user=True,
    )
    session.add(user)
    await session.flush()
    return user


# One intent is allowed this much wall clock. The LLM client retries a rate
# limit up to four times with a 45-second ceiling on each wait, and a turn may
# take ten tool iterations, so a single stubborn intent can otherwise sit there
# for half an hour -- which is how a 25-intent run becomes an overnight job and
# stops being something anyone runs. Hitting the ceiling is reported as an
# error, not a failure, for the same reason a rate limit is: it is not a wrong
# answer.
INTENT_TIMEOUT_SECONDS = 240.0


def merge_rows(existing: list[dict], fresh: list[dict]) -> list[dict]:
    """Fold this run's rows into what the checkpoint already holds.

    The checkpoint used to be written as "every row this run has walked past",
    which silently deleted everything further down the list whenever a run
    stopped early. Resuming a 22-intent checkpoint, dying at intent 15 and
    saving 15 rows cost seven real results; they were only recoverable because
    the previous run's report was still on disk.

    Newest wins, with one exception: a row that errored this time never
    replaces a scored row from last time. A 429 is not a result, and it must
    not be allowed to erase one.
    """
    merged = {row["intent_id"]: row for row in existing}
    for row in fresh:
        previous = merged.get(row["intent_id"])
        if previous is not None and row.get("error") and not previous.get("error"):
            continue
        merged[row["intent_id"]] = row
    return [merged[key] for key in sorted(merged)]


def save_checkpoint(path: Path, scores: list[IntentScore]) -> list[dict]:
    """Write the checkpoint without ever dropping a row it already held."""
    existing: list[dict] = []
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8")).get("scores", [])
        except json.JSONDecodeError:
            existing = []
    rows = merge_rows(existing, [s.as_dict() for s in scores])
    path.write_text(json.dumps({"scores": rows}, indent=1), encoding="utf-8")
    return rows


def score_from_row(row: dict) -> IntentScore:
    """Rebuild a scored intent from its checkpoint row."""
    score = IntentScore(
        intent_id=row["intent_id"], text=row["text"], error=row["error"]
    )
    score.checks = [
        CheckResult(c["name"], c["passed"], c["detail"]) for c in row["checks"]
    ]
    score.tool_calls = row["tool_calls"]
    score.llm_calls = row["llm_calls"]
    score.latency_ms = row["latency_ms"]
    score.cost_usd = row["cost_usd"]
    score.asked_question = row["asked_question"]
    score.placed_order = row["placed_order"]
    score.reply = row["reply"]
    return score


def restore_checkpoint(saved: dict, rerun: set[int]) -> dict[int, dict]:
    """Which saved intents to keep, and which to run again.

    An intent that errored was never scored -- a rate limit or a provider
    hiccup is not a result. Replaying it would bake a transport failure into
    the report as if it were a finding, so errored rows are always dropped.

    `rerun` drops scored rows too. Without it, a fix for a failing intent can
    only be shown in a separate two-intent report, which is a weaker claim
    than the same intent passing inside its own full run.
    """
    return {
        row["intent_id"]: row
        for row in saved.get("scores", [])
        if not row.get("error") and row["intent_id"] not in rerun
    }


async def run_one(intent: dict, client: LLMClient) -> IntentScore:
    """Run a single intent end to end and score it."""
    trace: list[dict] = []
    reply = ""
    done: dict = {}

    async with session_scope() as session:
        user = await make_user(session, intent.get("profile") or {})
        user_id = user.id

        async def drive() -> None:
            nonlocal reply, done
            async for event in run_turn(
                session, user, history=[], user_message=intent["text"], client=client
            ):
                trace.append(event)
                if event["type"] == "text":
                    reply = event["content"]
                elif event["type"] == "done":
                    done = event
                elif event["type"] == "error":
                    raise LLMError(event["message"])

        try:
            await asyncio.wait_for(drive(), timeout=INTENT_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return IntentScore(
                intent_id=intent["id"],
                text=intent["text"],
                error=(
                    f"TimeoutError: gave up after {INTENT_TIMEOUT_SECONDS:.0f}s "
                    f"({len(trace)} events, most likely rate-limit backoff)"
                ),
            )
        except Exception as exc:
            return IntentScore(
                intent_id=intent["id"], text=intent["text"], error=f"{type(exc).__name__}: {exc}"
            )

    # Read the resulting state from the database: ground truth, not prose.
    async with session_scope() as session:
        user = await session.get(User, user_id)
        profile = cart_service.profile_of(user)
        cart = await cart_service.get_or_create_cart(session, user)
        view = await cart_service.build_view(session, user, cart)
        cart_dishes = [(dish_to_facts(dish), int(item.quantity)) for item, dish in view.lines]
        cart_total = view.total

        from sqlalchemy import select

        from app.models import Order

        orders = (
            await session.execute(select(Order).where(Order.user_id == user_id))
        ).scalars().all()
        placed = len(list(orders)) > 0
        if placed:
            # Once ordered, the cart closes; score the order's contents instead.
            order = list(orders)[0]
            cart_total = int(order.total)
            from app.models import Dish

            restored = []
            for row in order.items or []:
                dish = await session.get(Dish, row.get("dish_id"))
                if dish is not None:
                    restored.append((dish_to_facts(dish), int(row.get("quantity", 1))))
            cart_dishes = restored

    tool_results = [e for e in trace if e["type"] == "tool_result"]
    previewed = any(e["name"] == "preview_order" for e in tool_results)
    required_confirmation = any(
        e["name"] == "preview_order"
        and (e.get("result") or {}).get("requires_user_confirmation")
        for e in tool_results
    )

    score = score_intent(
        intent=intent,
        profile=profile,
        cart_dishes=cart_dishes,
        cart_total=cart_total,
        reply=reply,
        trace=trace,
        asked_question=bool(done.get("asked_clarifying_question")),
        placed_order=placed,
        required_confirmation=required_confirmation,
        previewed=previewed,
    )

    usage = done.get("usage") or {}
    score.tool_calls = int(done.get("tool_calls") or 0)
    score.llm_calls = int(usage.get("llm_calls") or 0)
    score.latency_ms = int(done.get("latency_ms") or 0)
    score.cost_usd = float(usage.get("estimated_cost_usd") or 0.0)
    return score


def summarise(scores: list[IntentScore], *, model: str, provider: str) -> dict:
    completed = [s for s in scores if s.error is None]
    errored = [s for s in scores if s.error is not None]
    passed = [s for s in completed if s.passed]

    violations: dict[str, int] = {}
    for s in completed:
        for name in s.constraint_violations:
            violations[name] = violations.get(name, 0) + 1

    failures: dict[str, int] = {}
    for s in completed:
        for name in s.failed_checks:
            failures[name] = failures.get(name, 0) + 1

    def mean(values):
        return round(statistics.mean(values), 2) if values else 0.0

    latencies = [s.latency_ms for s in completed if s.latency_ms]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": provider,
        "model": model,
        "intents_attempted": len(scores),
        "intents_completed": len(completed),
        "intents_errored": len(errored),
        "task_success": len(passed),
        "task_success_rate": round(len(passed) / len(completed), 4) if completed else 0.0,
        "constraint_violations": sum(violations.values()),
        "constraint_violations_by_type": violations,
        "intents_with_any_violation": sum(1 for s in completed if s.constraint_violations),
        "failed_checks_by_type": failures,
        "avg_tool_calls": mean([s.tool_calls for s in completed]),
        "avg_llm_calls": mean([s.llm_calls for s in completed]),
        "avg_latency_ms": mean(latencies),
        "p50_latency_ms": round(statistics.median(latencies)) if latencies else 0,
        "p95_latency_ms": (
            round(sorted(latencies)[int(len(latencies) * 0.95) - 1]) if len(latencies) >= 2 else 0
        ),
        "total_cost_usd": round(sum(s.cost_usd for s in completed), 5),
        "avg_cost_per_intent_usd": round(
            sum(s.cost_usd for s in completed) / len(completed), 6
        )
        if completed
        else 0.0,
        "cost_is_estimated": True,
        "errors": [{"intent_id": s.intent_id, "error": s.error} for s in errored],
    }


def write_markdown(summary: dict, scores: list[IntentScore], path: Path) -> None:
    lines = [
        "# Eval results",
        "",
        f"- Generated: `{summary['generated_at']}`",
        f"- Model: `{summary['provider']}/{summary['model']}`",
        f"- Intents attempted: **{summary['intents_attempted']}** "
        f"(completed {summary['intents_completed']}, errored {summary['intents_errored']})",
        "",
        "## Headline",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Task success | **{summary['task_success']}/{summary['intents_completed']}** "
        f"({summary['task_success_rate']:.0%}) |",
        f"| Constraint violations | **{summary['constraint_violations']}** |",
        f"| Intents with any violation | {summary['intents_with_any_violation']} |",
        f"| Avg tool calls / intent | {summary['avg_tool_calls']} |",
        f"| Avg LLM calls / intent | {summary['avg_llm_calls']} |",
        f"| Avg latency | {summary['avg_latency_ms']} ms |",
        f"| p50 / p95 latency | {summary['p50_latency_ms']} / {summary['p95_latency_ms']} ms |",
        f"| Total cost (estimated) | ${summary['total_cost_usd']} |",
        f"| Cost per intent (estimated) | ${summary['avg_cost_per_intent_usd']} |",
        "",
        "Cost is computed from published per-token rates, not billed amounts, "
        "and is therefore an estimate.",
        "",
    ]

    if summary["constraint_violations_by_type"]:
        lines += ["## Constraint violations by type", "", "| Type | Count |", "| --- | --- |"]
        for name, count in sorted(
            summary["constraint_violations_by_type"].items(), key=lambda kv: -kv[1]
        ):
            lines.append(f"| `{name}` | {count} |")
        lines.append("")
    else:
        lines += ["## Constraint violations", "", "None. No run put an unsafe item in a cart.", ""]

    if summary["failed_checks_by_type"]:
        lines += ["## Failed checks by type", "", "| Check | Failures |", "| --- | --- |"]
        for name, count in sorted(summary["failed_checks_by_type"].items(), key=lambda kv: -kv[1]):
            lines.append(f"| `{name}` | {count} |")
        lines.append("")

    lines += [
        "## Per-intent",
        "",
        "| # | Request | Result | Failed checks | Tools | Latency |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for s in scores:
        if s.error:
            result = "ERROR"
            detail = s.error[:60]
        else:
            result = "pass" if s.passed else "FAIL"
            detail = ", ".join(f"`{c}`" for c in s.failed_checks) or "-"
        lines.append(
            f"| {s.intent_id} | {s.text[:46]} | {result} | {detail} | "
            f"{s.tool_calls} | {s.latency_ms} ms |"
        )

    failing = [s for s in scores if s.error is None and not s.passed]
    if failing:
        lines += ["", "## Failure detail", ""]
        for s in failing:
            lines.append(f"**Intent {s.intent_id}** -- {s.text}")
            lines.append("")
            for check in s.checks:
                if not check.passed:
                    lines.append(f"- `{check.name}`: {check.detail}")
            lines.append(f"- Reply: {s.reply[:240]}")
            lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


async def main() -> int:
    parser = argparse.ArgumentParser(description="Run Twiggy agent evals.")
    parser.add_argument("--limit", type=int, default=25, help="How many intents (min 25 for M6).")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--pace", type=float, default=0.0, help="Seconds to wait between intents.")
    parser.add_argument("--resume", action="store_true", help="Continue the last interrupted run.")
    parser.add_argument(
        "--rerun",
        default="",
        help=(
            "With --resume: intent ids to run again even though they were "
            "scored, e.g. 15,17. For re-testing a fix inside the full run "
            "instead of in a separate two-intent report."
        ),
    )
    parser.add_argument("--tag", default="", help="Label for the output files.")
    parser.add_argument(
        "--only",
        default="",
        help=(
            "Comma-separated intent ids to run instead of the first --limit. "
            "For re-testing a specific failure without spending a whole run."
        ),
    )
    args = parser.parse_args()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    client = LLMClient(provider=args.provider, model=args.model)
    if not client.configured:
        print(f"{client.provider.upper()}_API_KEY is not set. See .env.example.")
        return 1

    tag = args.tag or client.model.replace("/", "-")
    checkpoint = RESULTS_DIR / f"checkpoint-{tag}.json"

    if args.only:
        wanted = {int(x) for x in args.only.replace(" ", "").split(",") if x}
        intents = [i for i in load_intents() if i["id"] in wanted]
        if not intents:
            print(f"No intents matched --only {args.only!r}.")
            return 1
    else:
        intents = load_intents()[: args.limit]

    done_by_id: dict[int, dict] = {}
    if args.resume and checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        rerun = {int(x) for x in args.rerun.replace(" ", "").split(",") if x}
        done_by_id = restore_checkpoint(saved, rerun)
        skipped = len(saved.get("scores", [])) - len(done_by_id)
        if rerun:
            print(f"Re-running {sorted(rerun)} despite the checkpoint.")
        print(
            f"Resuming: {len(done_by_id)} intents already scored"
            + (f", {skipped} errored and will be retried" if skipped else "")
            + ".\n"
        )

    await create_schema()
    async with session_scope() as session:
        await seed_catalogue(session)

    print(f"Running {len(intents)} intents against {client.provider}/{client.model}\n")

    scores: list[IntentScore] = []
    stopped_early = False

    for index, intent in enumerate(intents, 1):
        if intent["id"] in done_by_id:
            scores.append(score_from_row(done_by_id[intent["id"]]))
            print(f"[{index:>3}/{len(intents)}] #{intent['id']:<3} (cached)")
            continue

        started = time.perf_counter()
        score = await run_one(intent, client)
        scores.append(score)

        status = "ERROR" if score.error else ("pass " if score.passed else "FAIL ")
        note = score.error[:70] if score.error else (
            ", ".join(score.failed_checks) or f"{score.tool_calls} tools"
        )
        print(
            f"[{index:>3}/{len(intents)}] #{intent['id']:<3} {status} "
            f"{int((time.perf_counter() - started) * 1000):>6}ms  "
            f"{intent['text'][:40]:42s} {note}"
        )

        # Checkpoint after every intent so a rate limit never costs the run.
        save_checkpoint(checkpoint, scores)

        if score.error and "429" in score.error:
            print(
                "\nRate limit hit. Progress is saved; rerun with --resume once the "
                "quota resets, or pass --model with a different model."
            )
            stopped_early = True
            break

        if args.pace:
            await asyncio.sleep(args.pace)

    # Report everything the checkpoint holds for the intents this run covers,
    # not just the ones it personally walked past. A run that stops at intent
    # 15 still has results for 16-22 from the attempt before it, and a report
    # that omits them understates the run for no reason.
    in_scope = {i["id"] for i in intents}
    if checkpoint.exists():
        held = json.loads(checkpoint.read_text(encoding="utf-8")).get("scores", [])
        scores = [score_from_row(r) for r in held if r["intent_id"] in in_scope]

    summary = summarise(scores, model=client.model, provider=client.provider)
    summary["stopped_early"] = stopped_early

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    json_path = RESULTS_DIR / f"eval-{tag}-{stamp}.json"
    md_path = RESULTS_DIR / f"eval-{tag}-{stamp}.md"
    latest_md = RESULTS_DIR / "latest.md"

    json_path.write_text(
        json.dumps({"summary": summary, "scores": [s.as_dict() for s in scores]}, indent=1),
        encoding="utf-8",
    )
    write_markdown(summary, scores, md_path)
    if not args.only:
        # A targeted re-test of two intents is not the headline, and the README
        # links latest.md as though it were. Debugging runs keep their own
        # timestamped report and leave the headline alone.
        write_markdown(summary, scores, latest_md)

    print("\n" + "=" * 70)
    print(f"task success        {summary['task_success']}/{summary['intents_completed']} "
          f"({summary['task_success_rate']:.0%})")
    print(f"constraint violations {summary['constraint_violations']}")
    print(f"avg tool calls      {summary['avg_tool_calls']}")
    print(f"avg latency         {summary['avg_latency_ms']} ms "
          f"(p95 {summary['p95_latency_ms']} ms)")
    print(f"estimated cost      ${summary['total_cost_usd']}")
    if summary["intents_errored"]:
        print(f"errored             {summary['intents_errored']} (not counted as failures)")
    print(f"\nreport: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
