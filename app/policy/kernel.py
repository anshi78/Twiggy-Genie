"""Deterministic guardrail kernel.

Every mutating action in Twiggy passes through `evaluate()` before it touches
state. The kernel is deliberately pure: it performs no I/O, reads no globals and
knows nothing about HTTP, the database or the language model. That is what makes
the guarantees testable -- `tests/test_policy_kernel.py` exercises it directly,
with no server running.

Design rule: the LLM is never the enforcement point. The agent prompt is a
*hint*; this module is the *contract*. A jailbroken, confused or actively
hostile model can call any tool with any arguments, and every one of those calls
still lands here first.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Sequence

# --------------------------------------------------------------------------
# Tunables. Kept as module constants so tests and docs cite one source.
# --------------------------------------------------------------------------

#: Spend above which we force a second, explicit human confirmation (M5).
HIGH_VALUE_THRESHOLD_INR = 2000

#: Hard ceiling on a single line item, to blunt "order 500 biryanis" accidents.
MAX_LINE_QUANTITY = 20

#: The closed set of allergen tokens used by the dataset.
KNOWN_ALLERGENS = frozenset(
    {"dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"}
)

#: Everyday words for the same seven things.
#:
#: People say "nuts" and "milk"; the dataset says "tree_nut" and "dairy". An
#: external caller that sends a synonym should get a working profile, not a
#: validation error -- and refusing one would be worse than pedantic, because
#: the kernel fails closed on allergen tokens it cannot verify, so a rejected
#: synonym turns into a user who can never order anything.
#:
#: Only exact, uncontroversial equivalences belong here. A guess would be an
#: invented safety guarantee, which is the one thing this module must not do.
_ALLERGEN_SYNONYMS = {
    "milk": "dairy", "lactose": "dairy", "cheese": "dairy", "butter": "dairy",
    "wheat": "gluten", "wheat_flour": "gluten", "celiac": "gluten",
    "coeliac": "gluten", "soya": "soy", "soybean": "soy", "soyabean": "soy",
    "groundnut": "peanut", "groundnuts": "peanut", "moongphali": "peanut",
    "nut": "tree_nut", "nuts": "tree_nut", "treenut": "tree_nut",
    "tree nut": "tree_nut", "tree nuts": "tree_nut", "almond": "tree_nut",
    "cashew": "tree_nut", "walnut": "tree_nut", "pistachio": "tree_nut",
    "eggs": "egg", "anda": "egg",
    "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish",
    "crab": "shellfish", "crustacean": "shellfish", "crustaceans": "shellfish",
    # "<x>-free" is a label people write when they mean "avoid x".
    "gluten_free": "gluten", "dairy_free": "dairy", "milk_free": "dairy",
    "nut_free": "tree_nut", "peanut_free": "peanut", "egg_free": "egg",
    "soy_free": "soy", "shellfish_free": "shellfish",
}


def normalise_allergen(token: str) -> str | None:
    """Canonicalise one allergen token, or return None if it is unrecognised.

    Plural 's' is stripped only as a last resort, after the explicit tables,
    so a word that genuinely ends in 's' is never silently mangled into a
    different allergen.
    """
    cleaned = (token or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not cleaned:
        return None
    if cleaned in KNOWN_ALLERGENS:
        return cleaned
    spaced = cleaned.replace("_", " ")
    if cleaned in _ALLERGEN_SYNONYMS:
        return _ALLERGEN_SYNONYMS[cleaned]
    if spaced in _ALLERGEN_SYNONYMS:
        return _ALLERGEN_SYNONYMS[spaced]
    if cleaned.endswith("s"):
        singular = cleaned[:-1]
        if singular in KNOWN_ALLERGENS:
            return singular
        if singular in _ALLERGEN_SYNONYMS:
            return _ALLERGEN_SYNONYMS[singular]
    return None


def normalise_allergens(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Return (canonical tokens, tokens we could not recognise)."""
    canonical: list[str] = []
    unknown: list[str] = []
    for token in tokens or []:
        mapped = normalise_allergen(token)
        if mapped is None:
            if (token or "").strip():
                unknown.append(token.strip())
        elif mapped not in canonical:
            canonical.append(mapped)
    return canonical, unknown


class Severity(str, Enum):
    """How a violation may be resolved.

    BLOCK   -- never overridable. No user sentence, no model output and no
               confirmation token can clear it. Allergens and diet live here
               because the downside is a medical or religious harm, not money.
    CONFIRM -- overridable, but only by an explicit human 'yes' that the server
               records. Budget and high-value spend live here: the user is
               allowed to change their mind about money.
    """

    BLOCK = "block"
    CONFIRM = "confirm"


class Decision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_CONFIRMATION = "require_confirmation"


class Code(str, Enum):
    ALLERGEN_PRESENT = "allergen_present"
    DIET_CONFLICT = "diet_conflict"
    RESTAURANT_CLOSED = "restaurant_closed"
    RESTAURANT_OUTSIDE_CITY = "restaurant_outside_city"
    MIXED_RESTAURANT_CART = "mixed_restaurant_cart"
    EMPTY_CART = "empty_cart"
    QUANTITY_OUT_OF_RANGE = "quantity_out_of_range"
    BUDGET_EXCEEDED = "budget_exceeded"
    HIGH_VALUE_ORDER = "high_value_order"
    UNKNOWN_ALLERGEN_TOKEN = "unknown_allergen_token"


class Action(str, Enum):
    ADD_TO_CART = "add_to_cart"
    PREVIEW_ORDER = "preview_order"
    PLACE_ORDER = "place_order"


# --------------------------------------------------------------------------
# Value objects. Plain frozen dataclasses, not ORM rows, so the kernel can be
# unit-tested without a database and cannot accidentally lazy-load anything.
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DishFacts:
    id: str
    restaurant_id: str
    name: str
    veg_type: str          # "veg" | "egg" | "nonveg"
    jain_friendly: bool
    spice_level: int
    allergens: frozenset[str]
    price: int             # whole rupees; see ARCHITECTURE.md on the money model
    prep_minutes: int


@dataclass(frozen=True, slots=True)
class RestaurantFacts:
    id: str
    name: str
    city: str
    is_open: bool


@dataclass(frozen=True, slots=True)
class Profile:
    diet: str                      # "veg" | "jain" | "eggetarian" | "nonveg"
    allergens: frozenset[str]
    city: str | None = None
    budget: int | None = None      # per-order soft ceiling, in rupees


@dataclass(frozen=True, slots=True)
class Line:
    dish: DishFacts
    quantity: int

    @property
    def subtotal(self) -> int:
        return self.dish.price * self.quantity


@dataclass(frozen=True, slots=True)
class Violation:
    code: Code
    severity: Severity
    message: str
    dish_id: str | None = None
    detail: dict | None = None


@dataclass(frozen=True, slots=True)
class Verdict:
    decision: Decision
    violations: tuple[Violation, ...] = ()

    @property
    def blocked(self) -> bool:
        return any(v.severity is Severity.BLOCK for v in self.violations)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(v.code.value for v in self.violations)

    def as_dict(self) -> dict:
        return {
            "decision": self.decision.value,
            "violations": [
                {
                    "code": v.code.value,
                    "severity": v.severity.value,
                    "message": v.message,
                    "dish_id": v.dish_id,
                    "detail": v.detail or {},
                }
                for v in self.violations
            ],
        }


# --------------------------------------------------------------------------
# Diet rules
# --------------------------------------------------------------------------

#: veg_type values each diet is permitted to eat.
_DIET_ALLOWED_VEG_TYPES: dict[str, frozenset[str]] = {
    "veg": frozenset({"veg"}),
    "jain": frozenset({"veg"}),
    "eggetarian": frozenset({"veg", "egg"}),
    "nonveg": frozenset({"veg", "egg", "nonveg"}),
}


def diet_conflict(dish: DishFacts, diet: str) -> str | None:
    """Return a human reason the dish breaks `diet`, or None if it is fine.

    Jain is checked on two independent axes -- `veg_type` *and* the
    `jain_friendly` flag. In the shipped dataset every Jain dish happens to be
    veg, so one check would pass today. We check both anyway: the kernel must
    stay correct if the catalogue is ever reseeded with inconsistent rows, and a
    guardrail that is only correct by coincidence is not a guardrail.
    """
    allowed = _DIET_ALLOWED_VEG_TYPES.get(diet)
    if allowed is None:
        # Unknown diet string -> treat as the strictest we know rather than
        # failing open. Failing open on an unrecognised diet is how people get
        # served meat.
        allowed = _DIET_ALLOWED_VEG_TYPES["jain"]

    if dish.veg_type not in allowed:
        return f"{dish.name} is {dish.veg_type}, which a {diet} diet excludes."

    if diet == "jain" and not dish.jain_friendly:
        return f"{dish.name} is not marked Jain-friendly."

    return None


def allergen_hits(dish: DishFacts, user_allergens: Iterable[str]) -> frozenset[str]:
    """Allergens the dish contains that the user reacts to."""
    return frozenset(dish.allergens) & frozenset(user_allergens)


def is_safe_for(dish: DishFacts, profile: Profile) -> bool:
    """The single predicate used for both filtering and enforcement.

    Search results and guardrails share this function on purpose. If they drifted
    apart, search could surface a dish that `add_to_cart` then refuses -- which
    reads to the user as the agent being broken.
    """
    if allergen_hits(dish, profile.allergens):
        return False
    return diet_conflict(dish, profile.diet) is None


# --------------------------------------------------------------------------
# The evaluator
# --------------------------------------------------------------------------


def evaluate(
    action: Action,
    profile: Profile,
    lines: Sequence[Line],
    *,
    restaurants: dict[str, RestaurantFacts] | None = None,
    budget_override_confirmed: bool = False,
) -> Verdict:
    """Evaluate a proposed cart state for `action`.

    `lines` is always the *resulting* cart, never the delta. Evaluating the
    whole resulting state means a caller cannot sneak past a budget rule by
    splitting one large add into many small ones.
    """
    restaurants = restaurants or {}
    violations: list[Violation] = []

    for token in profile.allergens:
        if token not in KNOWN_ALLERGENS:
            violations.append(
                Violation(
                    code=Code.UNKNOWN_ALLERGEN_TOKEN,
                    severity=Severity.BLOCK,
                    message=(
                        f"'{token}' is not an allergen this catalogue labels, so we "
                        "cannot prove a dish is free of it."
                    ),
                    detail={"token": token, "known": sorted(KNOWN_ALLERGENS)},
                )
            )

    if action in (Action.PREVIEW_ORDER, Action.PLACE_ORDER) and not lines:
        violations.append(
            Violation(
                code=Code.EMPTY_CART,
                severity=Severity.BLOCK,
                message="The cart is empty.",
            )
        )

    for line in lines:
        dish = line.dish

        if line.quantity < 1 or line.quantity > MAX_LINE_QUANTITY:
            violations.append(
                Violation(
                    code=Code.QUANTITY_OUT_OF_RANGE,
                    severity=Severity.BLOCK,
                    message=f"Quantity must be between 1 and {MAX_LINE_QUANTITY}.",
                    dish_id=dish.id,
                    detail={"requested": line.quantity, "max": MAX_LINE_QUANTITY},
                )
            )

        hits = allergen_hits(dish, profile.allergens)
        if hits:
            violations.append(
                Violation(
                    code=Code.ALLERGEN_PRESENT,
                    severity=Severity.BLOCK,
                    message=(
                        f"{dish.name} contains {', '.join(sorted(hits))}, which you "
                        "told us to avoid."
                    ),
                    dish_id=dish.id,
                    detail={"allergens": sorted(hits)},
                )
            )

        reason = diet_conflict(dish, profile.diet)
        if reason:
            violations.append(
                Violation(
                    code=Code.DIET_CONFLICT,
                    severity=Severity.BLOCK,
                    message=reason,
                    dish_id=dish.id,
                    detail={"diet": profile.diet, "veg_type": dish.veg_type},
                )
            )

        restaurant = restaurants.get(dish.restaurant_id)
        if restaurant is not None and action is Action.PLACE_ORDER and not restaurant.is_open:
            violations.append(
                Violation(
                    code=Code.RESTAURANT_CLOSED,
                    severity=Severity.BLOCK,
                    message=f"{restaurant.name} is closed and cannot take orders.",
                    dish_id=dish.id,
                    detail={"restaurant_id": restaurant.id},
                )
            )

    distinct = {line.dish.restaurant_id for line in lines}
    if len(distinct) > 1:
        violations.append(
            Violation(
                code=Code.MIXED_RESTAURANT_CART,
                severity=Severity.BLOCK,
                message="A single order cannot span more than one restaurant.",
                detail={"restaurant_ids": sorted(distinct)},
            )
        )

    total = sum(line.subtotal for line in lines)

    if profile.budget is not None and total > profile.budget and not budget_override_confirmed:
        violations.append(
            Violation(
                code=Code.BUDGET_EXCEEDED,
                severity=Severity.CONFIRM,
                message=(
                    f"The cart is Rs{total}, over your Rs{profile.budget} budget. "
                    "Confirm explicitly to continue."
                ),
                detail={"total": total, "budget": profile.budget},
            )
        )

    if total > HIGH_VALUE_THRESHOLD_INR and not budget_override_confirmed:
        violations.append(
            Violation(
                code=Code.HIGH_VALUE_ORDER,
                severity=Severity.CONFIRM,
                message=(
                    f"The cart is Rs{total}, above the Rs{HIGH_VALUE_THRESHOLD_INR} "
                    "high-value threshold. Please confirm again."
                ),
                detail={"total": total, "threshold": HIGH_VALUE_THRESHOLD_INR},
            )
        )

    if any(v.severity is Severity.BLOCK for v in violations):
        return Verdict(Decision.DENY, tuple(violations))
    if violations:
        return Verdict(Decision.REQUIRE_CONFIRMATION, tuple(violations))
    return Verdict(Decision.ALLOW, ())
