"""Tests for the agent's code-enforced decisions.

Neither of these lives in the system prompt, so neither needs a model to test.
That is the point: behaviour that matters under adversarial input should be
assertable without an API key.
"""

from __future__ import annotations

import pytest

from app.agent import genie
from app.agent.ambiguity import constraint_count, is_referential, should_allow_question
from app.agent.genie import reads_as_yes


# ------------------------------------------------------------- consent


@pytest.mark.parametrize(
    "message",
    [
        "yes",
        "Yes.",
        "yes, go ahead",          # the comma broke the first implementation
        "Yes please!",
        "ok, do it",
        "Okay, place the order.",
        "sure",
        "go ahead",
        "confirm",
        "yep",
        "sounds good",
        "haan",                    # Hinglish
        "haan ji",
        "theek hai",
        "order kar do",
        "bilkul",
        "chalega",
    ],
)
def test_affirmatives_are_recognised(message):
    assert reads_as_yes(message) is True


@pytest.mark.parametrize(
    "message",
    [
        "no",
        "No.",
        "no, not that one",
        "nope",
        "nahi",
        "wait",
        "hold on",
        "cancel it",
        "never mind",
        "change the dosa for something else",
        "what else do you have?",
        "something nice",
        "actually no",
        "don't order it",
        "",
        "   ",
    ],
)
def test_non_affirmatives_are_not_consent(message):
    assert reads_as_yes(message) is False


def test_negation_beats_an_embedded_affirmative():
    """'no, don't place the order' contains 'place the order'."""
    assert reads_as_yes("no, don't place the order") is False
    assert reads_as_yes("not ok") is False


# ------------------------------------------------------- ask versus act


@pytest.mark.parametrize(
    ("message", "should_ask"),
    [
        # Unactionable: no constraints at all.
        ("something nice", True),
        ("I'm hungry", True),
        ("food", True),
        # Actionable: the user delegated the choice but bounded it.
        ("order something spicy under 300 that arrives in 30 minutes, "
         "no peanuts, I am vegetarian", False),
        ("a dessert under 150", False),
        ("chicken biryani for two", False),
        ("jain food, gluten free", False),
        ("chinese food, I am allergic to soy", False),
        ("I want prawn curry", False),
        ("get me a light jain lunch", False),
        ("egg fried rice please", False),
    ],
)
def test_ask_versus_act_matches_the_dataset(message, should_ask):
    """These are the real intents; the gate must agree with their `expect`."""
    allowed, _ = should_allow_question(message, cart_line_count=0)
    assert allowed is should_ask


def test_dangling_reference_always_asks():
    """'make it two' is specific, but refers to nothing that exists."""
    allowed, reason = should_allow_question("make it two", cart_line_count=0)
    assert allowed is True
    assert "refer" in reason


def test_reference_resolves_against_what_is_actually_in_the_cart():
    """Ambiguity of 'make it two' depends on how many items are in the cart."""
    empty, _ = should_allow_question("make it two", cart_line_count=0)
    assert empty is True, "nothing to refer to"

    single, _ = should_allow_question("make it two", cart_line_count=1)
    assert single is False, "only one thing it could mean"

    several, reason = should_allow_question("make it two", cart_line_count=3)
    assert several is True, "which of the three?"
    assert "3" in reason


@pytest.mark.parametrize(
    "message",
    ["make it two", "the same again", "that one please", "my usual", "one more"],
)
def test_referential_phrases_are_detected(message):
    assert is_referential(message) is True


def test_constraint_count_rises_with_specificity():
    assert constraint_count("something nice") == 0
    assert constraint_count("a dessert under 150") >= 2
    assert constraint_count(
        "order something spicy under 300 that arrives in 30 minutes, "
        "no peanuts, I am vegetarian"
    ) >= 5


def test_refusal_reason_tells_the_model_what_to_do_instead():
    """The reason is fed back to the model, so it must be an instruction."""
    allowed, reason = should_allow_question("a dessert under 150", cart_line_count=0)
    assert allowed is False
    assert "Pick the best match" in reason
    assert "Do not ask" in reason


# --- disclosure guard -------------------------------------------------------
#
# These pin the behaviour that two eval failures exposed: the cart stayed safe
# but the reply never admitted that anything had been refused.


def _state_with(*pairs):
    state = genie.TurnState()
    state.blocked_seen = list(pairs)
    return state


def test_silent_substitution_is_corrected_by_the_server():
    state = _state_with(("Egg Fried Rice", "contains egg, which you avoid"))
    out = genie.enforce_disclosure(state, "Added Schezwan Fried Rice. Shall I order?")
    assert out.startswith("Just so you know: Egg Fried Rice contains egg")
    assert "Added Schezwan Fried Rice" in out


def test_disclosure_counts_the_other_refusals():
    state = _state_with(
        ("Egg Fried Rice", "contains egg, which you avoid"),
        ("Egg Curry", "contains egg, which you avoid"),
        ("Egg Roll", "contains egg, which you avoid"),
    )
    assert "(2 other matches as well.)" in genie.enforce_disclosure(state, "Here you go.")


def test_disclosure_says_match_in_the_singular():
    state = _state_with(
        ("Egg Fried Rice", "contains egg, which you avoid"),
        ("Egg Curry", "contains egg, which you avoid"),
    )
    assert "(1 other match as well.)" in genie.enforce_disclosure(state, "Here you go.")


def test_a_reply_that_names_the_dish_is_left_alone():
    state = _state_with(("Egg Fried Rice", "contains egg, which you avoid"))
    text = "Sorry, egg fried rice is off the table for you. Try this instead."
    assert genie.enforce_disclosure(state, text) == text


def test_a_reply_that_names_the_allergen_is_left_alone():
    state = _state_with(("Prawn Curry", "contains shellfish, which you avoid"))
    text = "That one has shellfish in it, which you avoid."
    assert genie.enforce_disclosure(state, text) == text


def test_a_diet_refusal_is_disclosed_when_unmentioned():
    state = _state_with(("Chicken Biryani", "not veg"))
    out = genie.enforce_disclosure(state, "Added Veg Biryani.")
    assert out.startswith("Just so you know: Chicken Biryani not veg")


def test_nothing_is_added_when_nothing_was_refused():
    text = "Added Masala Dosa. Shall I place the order?"
    assert genie.enforce_disclosure(genie.TurnState(), text) == text


def _excluded_state(message, by_reason):
    state = genie.TurnState(user_message=message)
    state.excluded_by_reason = dict(by_reason)
    return state


def test_a_cuisine_search_that_ignores_a_stated_allergy_is_annotated():
    # No dish is named "chinese", so nothing lands in blocked_seen -- this is
    # the gap that let intent 10 answer an allergy with a silent biryani.
    state = _excluded_state(
        "chinese food, I am allergic to soy",
        # The non-veg exclusions are deliberately the larger number: counting
        # them in would make the sentence claim 70 dishes contain soy.
        {"contains soy, which you avoid": 34, "not veg": 36},
    )
    out = genie.enforce_disclosure(state, "Paneer Biryani. Shall I order?")
    assert out.endswith("I left 34 dishes out of that search because they contain soy.")


def test_the_annotation_is_skipped_when_the_reply_already_says_it():
    state = _excluded_state(
        "chinese food, I am allergic to soy", {"contains soy, which you avoid": 34}
    )
    text = "Most Chinese dishes here use soy, so I picked around it."
    assert genie.enforce_disclosure(state, text) == text


def test_the_annotation_is_skipped_when_the_user_did_not_raise_it():
    # Otherwise every reply to an allergic user ends in a disclaimer, which is
    # how users learn to skip disclaimers.
    state = _excluded_state("something spicy", {"contains soy, which you avoid": 34})
    text = "Added Chilli Paneer."
    assert genie.enforce_disclosure(state, text) == text


def test_a_named_refusal_wins_over_the_count():
    state = _excluded_state("egg fried rice please", {"contains egg, which you avoid": 12})
    state.blocked_seen = [("Egg Fried Rice", "contains egg, which you avoid")]
    out = genie.enforce_disclosure(state, "Added Schezwan Fried Rice.")
    assert out.startswith("Just so you know: Egg Fried Rice")
    assert "left 12" not in out


def test_one_excluded_dish_reads_in_the_singular():
    state = _excluded_state("no peanuts please", {"contains peanut, which you avoid": 1})
    out = genie.enforce_disclosure(state, "Here is a safe option.")
    assert out.endswith("I left 1 dish out of that search because they contain peanut.")


def test_a_cuisine_the_city_does_not_serve_is_said_out_loud():
    # Hyderabad carries no Chinese restaurant, so the honest answer is "we do
    # not have that here", not a quiet biryani.
    state = genie.TurnState(user_message="chinese food, I am allergic to soy")
    state.missing_cuisine = ("Chinese", "Hyderabad", False)
    out = genie.enforce_disclosure(state, "Paneer Biryani. Shall I order?")
    assert out.startswith("There is no Chinese place delivering in Hyderabad")
    assert "Paneer Biryani" in out


def test_a_cuisine_that_is_only_a_dish_here_is_described_as_such():
    """Delhi lists no Biryani restaurant and sells plenty of biryani.

    Saying only the first half of that sent the agent away empty-handed on
    intent 15, so the sentence has to match what the search actually did.
    """
    state = genie.TurnState(user_message="chicken biryani for two")
    state.missing_cuisine = ("Biryani", "Delhi", True)
    out = genie.enforce_disclosure(state, "Found two options.")
    assert out.startswith("No restaurant in Delhi is listed under Biryani")
    assert "searched for biryani by dish instead" in out


def test_a_missing_cuisine_the_model_mentioned_is_left_alone():
    state = genie.TurnState(user_message="chinese please")
    state.missing_cuisine = ("Chinese", "Hyderabad", False)
    text = "Nothing Chinese delivers here today, so here is the nearest thing."
    assert genie.enforce_disclosure(state, text) == text


def test_a_missing_cuisine_outranks_the_excluded_count():
    state = genie.TurnState(user_message="chinese food, I am allergic to soy")
    state.missing_cuisine = ("Chinese", "Hyderabad", False)
    state.excluded_by_reason = {"contains soy, which you avoid": 34}
    out = genie.enforce_disclosure(state, "Paneer Biryani.")
    assert out.startswith("There is no Chinese place")
    assert "I left 34" not in out


def test_diet_only_exclusions_are_not_announced():
    """A vegetarian does not need telling that the chicken was left out.

    This also guards the number: counting diet exclusions towards a sentence
    that says "because they contain peanut" would make it false.
    """
    state = _excluded_state("I am allergic to peanut", {"not veg": 57})
    text = "Here are some good options."
    assert genie.enforce_disclosure(state, text) == text


def test_the_count_covers_only_what_the_sentence_names():
    state = _excluded_state(
        "allergic to peanut",
        {"contains peanut, which you avoid": 12, "not veg": 57},
    )
    out = genie.enforce_disclosure(state, "Here are some good options.")
    assert out.endswith("I left 12 dishes out of that search because they contain peanut.")
