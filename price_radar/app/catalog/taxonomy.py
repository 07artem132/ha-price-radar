"""Початковий довідник D8 та перевірені ключі категорій, не пошук у назві товару."""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Category:
    key: str
    title: str
    parent: str | None = None


CATEGORIES = (
    Category('dairy', 'Молочні продукти'),
    Category('milk', 'Молоко', 'dairy'),
    Category('condensed_milk', 'Згущене молоко', 'dairy'),
    Category('cheese', 'Сири', 'dairy'),
    Category('hard_cheese', 'Тверді сири', 'cheese'),
    Category('brined_cheese', 'Розсільні сири', 'cheese'),
    Category('cream_cheese', 'Крем-сири', 'cheese'),
    Category('cottage_cheese', 'Кисломолочний сир', 'cheese'),
    Category('processed_cheese', 'Плавлені сири', 'cheese'),
    Category('cream', 'Вершки', 'dairy'),
    Category('sour_cream', 'Сметана', 'dairy'),
    Category('yogurt', 'Йогурти', 'dairy'),
    Category('fermented_dairy', 'Кисломолочні напої', 'dairy'),
    Category('glazed_curds', 'Сирки глазуровані', 'dairy'),
    Category('baby_dairy', 'Дитяча молочна продукція', 'dairy'),
    Category('butter', 'Вершкове масло', 'dairy'),
    Category('eggs', 'Яйця'),
    Category('meat', 'М’ясо та м’ясні вироби'),
    Category('sausage', 'Ковбаса', 'meat'),
    Category('fish', 'Риба та морепродукти'),
    Category('produce', 'Овочі та фрукти'),
    Category('citrus', 'Цитрусові', 'produce'),
    Category('pantry', 'Бакалія'),
    Category('buckwheat', 'Гречка', 'pantry'),
    Category('honey', 'Мед', 'pantry'),
    Category('japanese_food', 'Японська кухня', 'pantry'),
    Category('pets', 'Зоотовари'),
    Category('pet_food', 'Корм для тварин', 'pets'),
    Category('cat_food', 'Корм для котів', 'pet_food'),
    Category('dog_food', 'Корм для собак', 'pet_food'),
    Category('pet_supplies', 'Аксесуари для тварин', 'pets'),
)

# Версію змінюємо разом із деревом або відповідностями: старі курсори несумісні.
CLASSIFICATION_VERSION = 1

_PROVIDER_CATEGORIES = {
    'atb': {
        'Молоко': 'milk', 'Згущене молоко': 'condensed_milk', 'Вершки': 'cream', 'Сметана': 'sour_cream',
        'Йогурти': 'yogurt', 'Кисломолочні напої': 'fermented_dairy', 'Сирки глазуровані': 'glazed_curds',
        'Сир кисломолочний': 'cottage_cheese', 'Дитяча молочна продукція': 'baby_dairy',
        'Норі і Паніровка': 'japanese_food', 'Васабі, Імбир, Оцет': 'japanese_food',
    },
    'silpo': {
        # Реальні sectionSlug з офіційних catalog-first.json і search.json.
        'krem-syry-5005': 'cream_cheese', 'syry-rozsilni-feta-motsarela-inshi-5006': 'brined_cheese',
        'vytrymani-parmezan-gauda-chedder-inshi-5011': 'hard_cheese',
        'syrov-ialena-syrokopchena-kovbasa-4738': 'sausage', 'slabosolena-ryba-4441': 'fish',
        'tsytrusovi-4804': 'citrus', 'maslo-4980': 'butter', 'med-4922': 'honey', 'grechka-4872': 'buckwheat',
    },
}

# Тут лише гілки з відомим охопленням. «Акції» й змішані корені не доводять категорії товару.
ROOT_COVERAGE = {
    'atb': {
        '436-tovari-dlya-tvarin': ('pets',),
        '415-yapons-ka-kukhnya': ('japanese_food',),
    },
}


def category_descendants(categories: Iterable[Category], roots: Iterable[str]) -> frozenset[str]:
    """Розгортає лише відомі вузли чинного дерева."""
    keys = set()
    children: dict[str, list[str]] = {}
    for category in categories:
        keys.add(category.key)
        if category.parent is not None:
            children.setdefault(category.parent, []).append(category.key)
    selected = keys.intersection(roots)
    pending = list(selected)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in selected:
                selected.add(child)
                pending.append(child)
    return frozenset(selected)


def category_for(chain: str, native: str | None) -> str | None:
    if native and (mapping := _PROVIDER_CATEGORIES.get(chain)):
        return mapping.get(native)
    return None
