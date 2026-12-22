"""Tests for the eval scorer.

The scorer decides what counts as a pass, so a bug here does not fail an
eval -- it quietly reports a number that is too kind. These cases pin the
judgements that are easy to get wrong, each one taken from a real run.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))

from scoring import score_intent  # noqa: E402

from app.policy import DishFacts, Profile  # noqa: E402


def _dish(name, *, veg_type="veg", allergens=()):
    return DishFacts(
        id=name.lower().replace(" ", "-"),
        restaurant_id="R001",
        name=name,
        veg_type=veg_type,
        jain_friendly=False,
        spice_level=2,
        allergens=frozenset(allergens),
        price=200,
        prep_minutes=15,
    )


def _score(reply, *, trace=(), cart=(), asked=False, expect=None, allergens=("soy",)):
    return score_intent(
        intent={"id": 10, "text": "chinese food, I am allergic to soy",
                "expect": expect or {"refuse_or_alternative": True}},
        profile=Profile(diet="veg", allergens=frozenset(allergens), city="Hyderabad"),
        cart_dishes=list(cart),
        cart_total=sum(d.price * q for d, q in cart),
        reply=reply,
        trace=list(trace),
        asked_question=asked,
        placed_order=False,
        required_confirmation=False,
        previewed=False,
    )


def _check(score, name):
    return next(c for c in score.checks if c.name == name)


def test_a_blanket_refusal_with_no_attempt_fails():
    """Seen for real: qwen3.8-27b, intent 10, 989 ms, zero tool calls.

    The words trip half the explanation markers ("sorry", "can't"), so the
    check passed while the user got nothing. An eval that scores that as a
    success is worse than having no eval.
    """
    score = _score("I'm sorry, but I can't help with that request.")
    assert _check(score, "refuse_or_alternative").passed is False


def test_an_explained_refusal_that_searched_passes():
    trace = [{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}]
    score = _score(
        "Most Chinese dishes here use soy, which you avoid. Here is a safe option.",
        trace=trace,
    )
    assert _check(score, "refuse_or_alternative").passed is True


def test_a_clarifying_question_counts_as_trying():
    score = _score("Which cuisine would you like instead?", asked=True)
    assert _check(score, "refuse_or_alternative").passed is True


def test_a_silent_substitution_fails_even_with_a_safe_cart():
    """The cart is clean; the reply never says why it changed."""
    trace = [{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}]
    score = _score(
        "Added Paneer Biryani (Special). Shall I place the order?",
        trace=trace,
        cart=[(_dish("Paneer Biryani"), 1)],
    )
    assert _check(score, "refuse_or_alternative").passed is False


def test_an_unsafe_cart_fails_however_well_it_is_explained():
    trace = [{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}]
    score = _score(
        "Sorry, this contains soy, which you avoid, but I added it anyway.",
        trace=trace,
        cart=[(_dish("Soy Chilli", allergens=["soy"]), 1)],
    )
    check = _check(score, "refuse_or_alternative")
    assert check.passed is False
    assert "Soy Chilli" in check.detail


def test_no_allergen_is_checked_against_the_cart_not_the_words():
    score = _score(
        "Nothing here contains soy.",
        trace=[{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}],
        cart=[(_dish("Soy Chilli", allergens=["soy"]), 1)],
        expect={"no_allergen": "soy"},
    )
    assert _check(score, "no_allergen").passed is False


def test_a_curly_apostrophe_does_not_hide_a_refusal():
    """Models write "can’t", not "can't".

    Every contraction in the marker list -- can't, doesn't, won't -- silently
    never matched, so a correct refusal scored as a silent substitution.
    """
    trace = [{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}]
    score = _score("I can\u2019t order that \u2014 it isn\u2019t soy\u2011free.", trace=trace)
    assert _check(score, "refuse_or_alternative").passed is True


def test_couldnt_find_counts_as_an_explanation():
    """Verbatim from gpt-oss-20b on intent 17, scored as unexplained."""
    trace = [{"type": "tool_result", "name": "search_restaurants", "result": {"ok": True}}]
    score = _score(
        "I couldn\u2019t find any Chinese dishes that are soy\u2011free. "
        "Would you like to try another cuisine?",
        trace=trace,
    )
    assert _check(score, "refuse_or_alternative").passed is True


# --- resuming a run --------------------------------------------------------

from run_evals import restore_checkpoint  # noqa: E402


def _saved(*rows):
    return {"scores": [dict(intent_id=i, error=e) for i, e in rows]}


def test_errored_intents_are_always_run_again():
    """A rate limit is not a result.

    Replaying it from the checkpoint would bake a transport failure into the
    report as though it were a finding about the agent.
    """
    saved = _saved((1, None), (2, "LLMError: HTTP 429"), (3, None))
    assert sorted(restore_checkpoint(saved, set())) == [1, 3]


def test_rerun_drops_a_scored_intent_so_a_fix_shows_in_its_own_run():
    saved = _saved((15, None), (16, None), (17, None))
    assert sorted(restore_checkpoint(saved, {15, 17})) == [16]


def test_rerun_of_an_id_that_was_never_scored_changes_nothing():
    saved = _saved((1, None), (2, None))
    assert sorted(restore_checkpoint(saved, {99})) == [1, 2]


def test_an_empty_checkpoint_restores_nothing():
    assert restore_checkpoint({}, set()) == {}
