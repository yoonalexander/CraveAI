from __future__ import annotations

import re
from typing import Literal

IngredientStatus = Literal["absent", "present", "unknown", "conflicting"]

_PLURALS = {
    "berries": "berry",
    "eggs": "egg",
    "mushrooms": "mushroom",
    "nuts": "nut",
    "onions": "onion",
    "peanuts": "peanut",
    "tomatoes": "tomato",
    "tree nuts": "tree nut",
}
_INGREDIENT_FORMS = {singular: plural for plural, singular in _PLURALS.items()}
_INGREDIENT_FORMS.update(_PLURALS)

_DISH_NAME = (
    r"(?:(?:vegetable|chicken|beef|noodle|spicy|miso|tomato) )*"
    r"(?:curry|dumplings|noodles|pizza|ramen|salad|sandwich|soup|stew|tacos)"
)
_LIMITED_SCOPE = re.compile(
    r"\b(?:choose|choice|except|if|may|might|optional|options?|"
    r"on request|substitutes?|surcharge|upgrade)\b"
)
_CROSS_CONTACT = re.compile(
    r"\b(?:cross[- ]conta(?:ct|mination)|traces? of|"
    r"shared (?:equipment|facilit(?:y|ies)|fryers?|kitchens?))\b"
)
_STANDALONE_QUALIFIER = re.compile(
    r"(?:available )?(?:only )?(?:(?:on|upon) request|if requested)(?: only)?|not guaranteed"
)
_NEGATED_PREFIX = re.compile(
    r"\b(?:no|not|without|free from|free of|avoid(?:s|ing)?)\b"
)


def ingredient_status(label: str, detail: str, ingredient: str) -> IngredientStatus:
    """Classify statements about recipe ingredients from a single menu item."""
    ingredient = _normalize(ingredient)
    if not ingredient:
        return "unknown"

    forms = (ingredient, _INGREDIENT_FORMS.get(ingredient, ingredient))
    term = rf"(?<!\w)(?:{'|'.join(re.escape(form) for form in dict.fromkeys(forms))})(?!\w)"
    mention = re.compile(term)
    free = rf"{term}[- ]free"
    scope = r"(?:this|the) (?:dish|recipe|item)"
    absence = re.compile(
        rf"(?:"
        rf"(?:no|(?:made |prepared )?without|free (?:from|of)) {term}"
        rf"(?: in {scope})?"
        rf"|(?:{scope} )?(?:contains? no|does not contain|doesn't contain) {term}"
        rf"|{free}"
        rf"|{scope} is (?:{free}|free (?:from|of) {term})"
        rf")"
    )
    named_dish = re.compile(rf"(?:{free} {_DISH_NAME}|{_DISH_NAME} \({free}\))")

    absent = present = uncertain = False
    for index, field in enumerate((label, detail)):
        # Commas and line wrapping can occur inside a qualification such as
        # "No pork, unless requested". Separate only complete statements.
        for sentence in re.split(r"(?<=[.!?])\s+", _normalize(field)):
            statement = sentence.rstrip(".!")
            if _CROSS_CONTACT.search(statement) or _STANDALONE_QUALIFIER.fullmatch(statement):
                uncertain = True
            elif not mention.search(statement):
                continue
            elif statement.endswith("?") or _LIMITED_SCOPE.search(statement):
                uncertain = True
            elif absence.fullmatch(statement) or (index == 0 and named_dish.fullmatch(statement)):
                absent = True
            else:
                for clause in re.split(r";|\b(?:but|however|yet)\b", statement):
                    for match in mention.finditer(clause):
                        prefix = clause[:match.start()]
                        suffix = clause[match.end():]
                        if _NEGATED_PREFIX.search(prefix) or re.match(r"[- ]free\b", suffix):
                            uncertain = True
                        else:
                            present = True

    if absent and present:
        return "conflicting"
    if present:
        return "present"
    if absent and not uncertain:
        return "absent"
    return "unknown"


def _normalize(value: str) -> str:
    value = value.casefold().replace("’", "'")
    value = re.sub("[‐‑–—]", "-", value)
    return " ".join(value.split())
