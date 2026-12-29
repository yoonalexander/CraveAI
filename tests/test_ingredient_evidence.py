import pytest

from backend.services.ingredient_evidence import ingredient_status


@pytest.mark.parametrize(
    ("label", "detail", "ingredient", "status"),
    [
        ("Soup", "No pork.", "pork", "absent"),
        ("Soup", "NO PEANUTS in this recipe.", "peanut", "absent"),
        ("Soup", "Made without peanut.", "peanuts", "absent"),
        ("Soup", "This dish doesn't contain peanuts.", "peanut", "absent"),
        ("Soup", "Does not contain peanuts.", "peanut", "absent"),
        ("Pork‑free soup", "", "pork", "absent"),
        ("Spicy soup (peanut-free)", "", "peanuts", "absent"),
        ("Soup", "The recipe is peanut-free.", "peanuts", "absent"),
        ("Peanut soup", "", "peanuts", "present"),
        ("Soup", "Contains peanuts.", "peanut", "present"),
        ("Soup", "Pork broth.", "pork", "present"),
        ("Soup", "", "pork", "unknown"),
        ("Soup", "With swordfish.", "fish", "unknown"),
        ("Soup", "No porkish seasoning.", "pork", "unknown"),
        ("Soup", "No pork added on request.", "pork", "unknown"),
        ("Soup", "No pork surcharge.", "pork", "unknown"),
        ("Soup", "No pork-free option.", "pork", "unknown"),
        ("Soup", "No pork in the garnish.", "pork", "unknown"),
        ("Soup", "No pork, unless requested.", "pork", "unknown"),
        ("Soup", "No pork?", "pork", "unknown"),
        ("Soup", "No pork. On request only.", "pork", "unknown"),
        ("Soup", "No peanuts. Only if requested.", "peanut", "unknown"),
        ("Soup without", "pork", "pork", "present"),
        ("No", "pork", "pork", "present"),
        ("Soup", "No pork. Pork broth.", "pork", "conflicting"),
        ("Pork broth soup", "No pork.", "pork", "conflicting"),
        ("Pork-free soup", "The broth contains pork.", "pork", "conflicting"),
        ("Soup", "No pork. The broth contains pork.", "pork", "conflicting"),
        ("Soup", "May contain peanuts.", "peanut", "unknown"),
        ("Soup", "No peanuts. May contain traces of peanuts.", "peanut", "unknown"),
        ("Soup", "No peanuts. Shared equipment.", "peanuts", "unknown"),
        ("Soup", "No peanuts. May contain milk.", "peanut", "absent"),
    ],
)
def test_ingredient_status(label, detail, ingredient, status):
    assert ingredient_status(label, detail, ingredient) == status
