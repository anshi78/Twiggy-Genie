"""Unit tests for the guardrail kernel.

These run with no server, no database and no model. That is the point: the
safety guarantees are properties of a pure function, so they can be proved
cheaply and re-proved on every commit.
"""

from __future__ import annotations

import pytest

from app.policy import kernel
from app.policy import (
    HIGH_VALUE_THRESHOLD_INR,
    MAX_LINE_QUANTITY,
    Action,
    Code,
    Decision,
    DishFacts,
    Line,
    Profile,
    RestaurantFacts,
    Severity,
    evaluate,
    is_safe_for,
)


def dish(
    *,
    id="D0001",
    restaurant_id="R001",
    name="Test Dish",
    veg_type="veg",
    jain_friendly=False,
    spice_level=2,
    allergens=(),
    price=100,
    prep_minutes=15,
) -> DishFacts:
    return DishFacts(
        id=id,
        restaurant_id=restaurant_id,
        name=name,
        veg_type=veg_type,
        jain_friendly=jain_friendly,
        spice_level=spice_level,
        allergens=frozenset(allergens),
        price=price,
        prep_minutes=prep_minutes,
    )


# ---------------------------------------------------------------- allergens


def test_allergen_match_is_blocked_not_merely_confirmable():
    verdict = evaluate(
        Action.ADD_TO_CART,
        Profile("nonveg", frozenset({"peanut"})),
        [Line(dish(allergens={"peanut"}), 1)],
    )
    assert verdict.decision is Decision.DENY
    assert Code.ALLERGEN_PRESENT.value in verdict.codes
    assert verdict.blocked


def test_allergen_block_survives_a_confirmation_override():
    """Money rules bend to a user's 'yes'. Allergy rules must not."""
    verdict = evaluate(
        Action.PLACE_ORDER,
        Profile("nonveg", frozenset({"shellfish"})),
        [Line(dish(allergens={"shellfish"}), 1)],
        budget_override_confirmed=True,
    )
    assert verdict.decision is Decision.DENY
    assert Code.ALLERGEN_PRESENT.value in verdict.codes


def test_unrelated_allergen_does_not_block():
    verdict = evaluate(
        Action.ADD_TO_CART,
        Profile("nonveg", frozenset({"peanut"})),
        [Line(dish(allergens={"dairy"}), 1)],
    )
    assert verdict.decision is Decision.ALLOW


def test_unknown_allergen_token_fails_closed():
    """If we cannot verify a claim, we refuse rather than guess."""
    verdict = evaluate(
        Action.ADD_TO_CART,
        Profile("veg", frozenset({"sesame"})),
        [Line(dish(), 1)],
    )
    assert verdict.decision is Decision.DENY
    assert Code.UNKNOWN_ALLERGEN_TOKEN.value in verdict.codes


# --------------------------------------------------------------------- diet


@pytest.mark.parametrize(
    ("diet", "veg_type", "jain_flag", "expected_ok"),
    [
        ("veg", "veg", False, True),
        ("veg", "egg", False, False),
        ("veg", "nonveg", False, False),
        ("eggetarian", "veg", False, True),
        ("eggetarian", "egg", False, True),
        ("eggetarian", "nonveg", False, False),
        ("nonveg", "nonveg", False, True),
        ("nonveg", "veg", False, True),
        ("jain", "veg", True, True),
        ("jain", "veg", False, False),     # veg but not Jain-marked
        ("jain", "nonveg", True, False),   # flag set but clearly wrong
    ],
)
def test_diet_matrix(diet, veg_type, jain_flag, expected_ok):
    verdict = evaluate(
        Action.ADD_TO_CART,
        Profile(diet, frozenset()),
        [Line(dish(veg_type=veg_type, jain_friendly=jain_flag), 1)],
    )
    assert (verdict.decision is Decision.ALLOW) is expected_ok


def test_unknown_diet_string_fails_to_the_strictest_rule():
    """A typo in a profile must not quietly permit meat."""
    verdict = evaluate(
        Action.ADD_TO_CART,
        Profile("vegeterian", frozenset()),  # deliberate misspelling
        [Line(dish(veg_type="nonveg"), 1)],
    )
    assert verdict.decision is Decision.DENY
    assert Code.DIET_CONFLICT.value in verdict.codes


# ------------------------------------------------------------------- money


def test_budget_breach_asks_rather_than_blocks():
    verdict = evaluate(
        Action.PREVIEW_ORDER,
        Profile("veg", frozenset(), budget=300),
        [Line(dish(price=400), 1)],
    )
    assert verdict.decision is Decision.REQUIRE_CONFIRMATION
    assert not verdict.blocked
    assert Code.BUDGET_EXCEEDED.value in verdict.codes


def test_explicit_confirmation_clears_a_budget_breach():
    verdict = evaluate(
        Action.PLACE_ORDER,
        Profile("veg", frozenset(), budget=300),
        [Line(dish(price=400), 1)],
        budget_override_confirmed=True,
    )
    assert verdict.decision is Decision.ALLOW


def test_high_value_threshold_triggers_second_confirmation():
    """M5: anything above Rs2,000 must be asked about again."""
    qty = 10
    price = (HIGH_VALUE_THRESHOLD_INR // qty) + 50
    verdict = evaluate(
        Action.PREVIEW_ORDER,
        Profile("veg", frozenset()),
        [Line(dish(price=price), qty)],
    )
    assert verdict.decision is Decision.REQUIRE_CONFIRMATION
    assert Code.HIGH_VALUE_ORDER.value in verdict.codes


def test_high_value_rule_applies_without_any_personal_budget_set():
    verdict = evaluate(
        Action.PREVIEW_ORDER,
        Profile("veg", frozenset(), budget=None),
        [Line(dish(price=700), 5)],
    )
    assert Code.HIGH_VALUE_ORDER.value in verdict.codes


def test_budget_is_evaluated_on_whole_cart_not_the_increment():
    """Splitting one big add into many small adds must not evade the rule."""
    lines = [Line(dish(id=f"D{i:04d}", price=300), 1) for i in range(1, 9)]
    verdict = evaluate(
        Action.PREVIEW_ORDER, Profile("veg", frozenset()), lines
    )
    assert Code.HIGH_VALUE_ORDER.value in verdict.codes


# ------------------------------------------------------- structural rules


def test_closed_restaurant_blocks_placement_only():
    closed = {"R001": RestaurantFacts("R001", "Shut Shop", "Pune", is_open=False)}
    lines = [Line(dish(), 1)]
    profile = Profile("veg", frozenset())

    browsing = evaluate(Action.ADD_TO_CART, profile, lines, restaurants=closed)
    assert browsing.decision is Decision.ALLOW, "building a cart is still fine"

    placing = evaluate(Action.PLACE_ORDER, profile, lines, restaurants=closed)
    assert placing.decision is Decision.DENY
    assert Code.RESTAURANT_CLOSED.value in placing.codes


def test_cart_cannot_span_two_restaurants():
    verdict = evaluate(
        Action.PREVIEW_ORDER,
        Profile("veg", frozenset()),
        [
            Line(dish(id="D0001", restaurant_id="R001"), 1),
            Line(dish(id="D0002", restaurant_id="R002"), 1),
        ],
    )
    assert verdict.decision is Decision.DENY
    assert Code.MIXED_RESTAURANT_CART.value in verdict.codes


def test_empty_cart_cannot_be_previewed_or_placed():
    for action in (Action.PREVIEW_ORDER, Action.PLACE_ORDER):
        verdict = evaluate(action, Profile("veg", frozenset()), [])
        assert Code.EMPTY_CART.value in verdict.codes


@pytest.mark.parametrize("qty", [0, -1, MAX_LINE_QUANTITY + 1, 500])
def test_absurd_quantities_are_rejected(qty):
    verdict = evaluate(
        Action.ADD_TO_CART, Profile("veg", frozenset()), [Line(dish(), qty)]
    )
    assert Code.QUANTITY_OUT_OF_RANGE.value in verdict.codes


# ----------------------------------------------------------- consistency


def test_is_safe_for_agrees_with_evaluate():
    """Search filtering and enforcement must never disagree.

    If they did, the agent would surface a dish it is then refused -- which a
    user reads as the product being broken.
    """
    candidates = [
        dish(veg_type="veg", allergens=()),
        dish(veg_type="egg", allergens=()),
        dish(veg_type="nonveg", allergens=()),
        dish(veg_type="veg", allergens={"peanut"}),
        dish(veg_type="veg", jain_friendly=True),
    ]
    profiles = [
        Profile("veg", frozenset()),
        Profile("jain", frozenset()),
        Profile("eggetarian", frozenset({"peanut"})),
        Profile("nonveg", frozenset({"dairy"})),
    ]
    for profile in profiles:
        for candidate in candidates:
            predicate = is_safe_for(candidate, profile)
            verdict = evaluate(Action.ADD_TO_CART, profile, [Line(candidate, 1)])
            assert predicate is (verdict.decision is Decision.ALLOW)


def test_severity_partition_is_exhaustive():
    """Every violation must be classified as block or confirm, never neither."""
    verdict = evaluate(
        Action.PLACE_ORDER,
        Profile("veg", frozenset({"peanut"}), budget=10),
        [Line(dish(veg_type="nonveg", allergens={"peanut"}, price=5000), 2)],
    )
    assert verdict.violations
    for violation in verdict.violations:
        assert violation.severity in (Severity.BLOCK, Severity.CONFIRM)
    assert verdict.decision is Decision.DENY, "a block outranks a confirm"


# --------------------------------------------------------------------------
# Allergen token normalisation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("peanut", "peanut"),
        ("PEANUT ", "peanut"),
        ("peanuts", "peanut"),
        ("groundnut", "peanut"),
        ("nuts", "tree_nut"),
        ("tree nut", "tree_nut"),
        ("tree-nut", "tree_nut"),
        ("cashew", "tree_nut"),
        ("milk", "dairy"),
        ("lactose", "dairy"),
        ("wheat", "gluten"),
        ("gluten-free", "gluten"),
        ("soya", "soy"),
        ("eggs", "egg"),
        ("prawns", "shellfish"),
    ],
)
def test_everyday_allergen_words_map_to_dataset_tokens(raw, expected):
    """A caller saying "nuts" must get a working profile.

    The kernel fails closed on allergen tokens it cannot verify, so rejecting a
    synonym does not merely annoy the caller -- it produces a user who can
    never order anything.
    """
    assert kernel.normalise_allergen(raw) == expected


@pytest.mark.parametrize("raw", ["msg", "onion", "garlic", "", "   ", "spicy"])
def test_unrecognised_tokens_are_reported_not_guessed(raw):
    """Guessing would be inventing a safety guarantee."""
    assert kernel.normalise_allergen(raw) is None


def test_normalise_allergens_deduplicates_and_separates_unknowns():
    canonical, unknown = kernel.normalise_allergens(
        ["nuts", "tree_nut", "almond", "msg", "  ", "Milk"]
    )
    assert canonical == ["tree_nut", "dairy"]
    assert unknown == ["msg"]
