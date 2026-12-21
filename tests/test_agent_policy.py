"""Tests for the agent's two code-enforced decisions.

Neither of these lives in the system prompt, so neither needs a model to test.
That is the point: behaviour that matters under adversarial input should be
assertable without an API key.
"""

from __future__ import annotations

import pytest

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
