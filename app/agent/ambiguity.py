"""Deciding whether a request is actionable, in code.

The agent's one clarifying question per turn (see `genie.TurnState`) is a
budget. This module decides whether spending it is legitimate at all.

The failing case that produced this module: for *"order something spicy under
300 that arrives in 30 minutes, no peanuts, I am vegetarian"* the agent found
exactly two qualifying dishes and asked which one the user wanted. That looks
careful and is actually a mistake -- the user said "something", which delegates
the choice. The question costs a round trip and returns nothing the user cared
about.

Contrast *"something nice"*, where asking is correct: there is no constraint of
any kind, so any dish is as defensible as any other and picking one is a guess
dressed up as a decision.

The distinction is not the word "something". Both requests contain it. It is
**how many constraints the request carries**:

    "something spicy under 300 ... no peanuts ... vegetarian"  -> 4+  -> act
    "something nice"                                           ->  0  -> ask

So: a request with real constraints is actionable even when vague, because the
constraints narrow the field to options the user would accept, and any of them
is a reasonable answer. A request with none is not actionable, because there is
nothing to narrow with.

One exception overrides the count: a **referring expression with no referent**.
"Make it two" is a perfectly constrained instruction about a dish that does not
exist yet. Guessing the referent invents an order the user never mentioned, so
these always ask regardless of how many constraints they carry.

This is a heuristic over user text and it will be wrong sometimes. It is tuned
so that its failure mode is asking slightly less often, never ordering
something unconstrained -- a redundant question wastes a turn, an unconstrained
order wastes money.
"""

from __future__ import annotations

import re

#: Words that carry a real constraint. Grouped only for readability; the
#: decision is a count, not a category.
_CONSTRAINT_TERMS: tuple[str, ...] = (
    # cuisines and dish families
    "biryani", "chinese", "dessert", "desserts", "healthy", "north indian",
    "south indian", "seafood", "street food", "dosa", "idli", "paneer",
    "chicken", "mutton", "fish", "prawn", "egg", "rice", "noodle", "noodles",
    "pizza", "burger", "roll", "thali", "curry", "tikka", "kebab", "samosa",
    "chaat", "pakora", "soup", "salad", "sandwich", "pasta", "momo", "momos",
    "fried rice", "butter masala", "chole", "bhature", "naan", "roti",
    "ice cream", "cake", "kulfi", "gulab jamun", "halwa", "sweet", "sweets",
    "coffee", "tea", "lassi", "juice", "shake",
    # attributes
    "spicy", "mild", "hot", "light", "heavy", "healthy", "fresh", "crispy",
    "cheap", "cheapest", "budget", "premium", "quick", "fast", "quickly",
    # diet and allergens
    "veg", "vegetarian", "nonveg", "non-veg", "non veg", "jain", "vegan",
    "eggetarian", "peanut", "peanuts", "dairy", "gluten", "soy", "tree nut",
    "tree_nut", "nuts", "shellfish", "allergic", "allergy",
    # meals and timing
    "breakfast", "lunch", "dinner", "snack", "brunch", "supper",
    "tonight", "today", "now", "minutes", "mins", "hour",
    # money
    "under", "below", "less than", "within", "maximum", "max", "budget",
    "rupees", "rs", "inr",
)

#: Phrases that point at something earlier in the conversation.
_REFERENTIAL_TERMS: tuple[str, ...] = (
    "make it", "same again", "the same", "that one", "this one", "those",
    "the usual", "my usual", "as before", "like last time", "another one",
    "add one more", "one more", "double it", "change it", "swap it",
    "instead of that", "remove it", "cancel it",
)

_NUMBER = re.compile(r"\b\d+\b")


def constraint_count(text: str) -> int:
    """How many distinct constraints the message carries."""
    lowered = (text or "").lower()
    found = {term for term in _CONSTRAINT_TERMS if term in lowered}

    # Any number is a constraint: a price ceiling, a deadline or a quantity.
    found.update(_NUMBER.findall(lowered))

    return len(found)


def is_referential(text: str) -> bool:
    """Whether the message refers to something not named in it."""
    lowered = (text or "").lower().strip()
    return any(term in lowered for term in _REFERENTIAL_TERMS)


def should_allow_question(
    user_message: str,
    *,
    cart_line_count: int = 0,
    min_constraints: int = 2,
) -> tuple[bool, str]:
    """May the agent spend its clarifying question on this message?

    Returns `(allowed, reason)`. The reason is fed back to the model, so it is
    phrased as an instruction rather than an explanation.

    A referring expression is resolved against the cart, because whether it is
    ambiguous depends entirely on what is in there:

        "make it two", empty cart        -> ask: there is no referent at all
        "make it two", one dish          -> act: it can only mean that dish
        "make it two", three dishes      -> ask: which of the three?
    """
    if is_referential(user_message):
        if cart_line_count == 0:
            return True, (
                "The user referred to something, but the cart is empty so there is "
                "nothing to refer to. Ask what they mean. Do not guess a dish."
            )
        if cart_line_count == 1:
            return False, (
                "The cart holds exactly one item, so the reference is unambiguous. "
                "Apply the change to it and confirm what you did."
            )
        return True, (
            f"The cart holds {cart_line_count} different items, so it is unclear "
            "which one the user means. Ask which."
        )

    count = constraint_count(user_message)
    if count >= min_constraints:
        return (
            False,
            (
                f"This request already carries {count} constraints, so it is "
                "actionable. The user delegated the choice to you. Pick the best "
                "match now, add it to the cart, preview the order, and say in one "
                "short sentence what you chose and why. Do not ask which one."
            ),
        )

    return True, f"only {count} constraint(s); not actionable without more detail"
