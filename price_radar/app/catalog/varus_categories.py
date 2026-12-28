"""Перевірені товарні category_id зі списку VARUS product_v2 (самовивіз 130723)."""

VARUS_CATEGORIES: dict[str, str] = {
    "53047": "milk",
    "53048": "cheese",
    "59280": "cheese",  # Тверді та напівтверді сири
    "59281": "cheese",  # Плавлені та копчені сири
    "59282": "brined_cheese",
    "59283": "cheese",  # Кремові та м’які сири
    "59285": "cottage_cheese",
    "53030": "sausage",
    "53034": "frankfurters",
    "59442": "canned_fish",
    "53244": "pets",
    "53246": "cat_food",
    "59505": "dog_food",
    "52876": "pantry",
    "52939": "pantry",  # Спеціальні соуси
    "52913": "pantry",  # Борошно та готові суміші для випікання
    "52895": "buckwheat",
    "52902": "rice",
    "52903": "pasta",
}
