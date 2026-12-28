"""Початковий довідник D8 та перевірені ключі категорій, не пошук у назві товару."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .atb_categories import ATB_SECTIONS
from .silpo_categories import DIRECT_GROUPS as SILPO_DIRECT_GROUPS
from .varus_categories import VARUS_CATEGORIES
from .zakaz_categories import ZAKAZ_CATEGORIES, ZAKAZ_ROOT_COVERAGE


@dataclass(frozen=True, slots=True)
class Category:
    key: str
    title: str
    parent: str | None = None


INITIAL_CATEGORIES = (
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

# Доповнення 0054 додаються до чинного дерева, а не замінюють його.
TAXONOMY_V2_ADDITIONS = (
    Category('soft_cheese', 'М’які сири', 'cheese'),
    Category('plant_milk', 'Рослинні напої замість молока'),
    Category('fresh_meat', 'Свіже м’ясо', 'meat'),
    Category('frankfurters', 'Сосиски та сардельки', 'meat'),
    Category('vegetables', 'Овочі', 'produce'),
    Category('bakery', 'Хліб та випічка'),
    Category('bread', 'Хліб', 'bakery'),
    Category('rice', 'Рис', 'pantry'),
    Category('pasta', 'Макаронні вироби', 'pantry'),
    Category('flour', 'Борошно', 'pantry'),
    Category('hot_drinks', 'Чай та кава'),
    Category('tea', 'Чай', 'hot_drinks'),
    Category('coffee', 'Кава', 'hot_drinks'),
    Category('household', 'Господарські товари'),
    Category('toilet_paper', 'Туалетний папір', 'household'),
)
TAXONOMY_V3_ADDITIONS = (
    Category('canned_fish', 'Рибні консерви', 'fish'),
    Category('lightly_salted_fish', 'Слабосолена риба', 'fish'),
)
CATEGORIES = (*INITIAL_CATEGORIES, *TAXONOMY_V2_ADDITIONS, *TAXONOMY_V3_ADDITIONS)


def provider_category_keys(parents: Mapping[str, str | None]) -> set[str]:
    """Власний однойменний вузол з іншим батьком не є доказом категорії магазину."""
    compatible = set()
    for node in CATEGORIES:
        if (node.key in parents and parents[node.key] == node.parent
                and (node.parent is None or node.parent in compatible)):
            compatible.add(node.key)
    return compatible


# Версію змінюємо разом із деревом або відповідностями: старі курсори несумісні.
CLASSIFICATION_VERSION = 15

_PROVIDER_CATEGORIES = {
    **ZAKAZ_CATEGORIES,
    'varus': VARUS_CATEGORIES,
    'atb': {name: key for section in ATB_SECTIONS.values() for name, key in section.categories.items()},
    # sectionSlug із товарних відповідей та slug із v1/uk/branches/{id}/categories на sf-ecom-api.silpo.ua.
    'silpo': {
        **SILPO_DIRECT_GROUPS,
        'tsytrusovi-4804': 'citrus',
        'moloko-vershky-237': 'dairy', 'syrky-glazurovani-5498': 'glazed_curds',
        'molochni-produkty-dlia-ditei-4994': 'baby_dairy', 'moloko-dlia-ditei-4995': 'baby_dairy',
        'yogurty-dytiachi-4997': 'baby_dairy', 'syrky-dytiachi-4998': 'baby_dairy',
        'bezlaktozna-molochna-produktsiia-5000': 'dairy',
        'syry-1468': 'cheese', 'syry-m-iaki-5476': 'soft_cheese',
        'syry-z-plisniavoiu-5002': 'cheese', 'syry-rozsolni-5477': 'brined_cheese',
        'syry-rozsilni-feta-motsarela-inshi-5006': 'brined_cheese', 'syry-tverdi-i-napivtverdi-5478': 'cheese',
        'krupnoporysti-maasdam-radamer-inshi-5012': 'cheese', 'napivtverdi-tenero-vershkovyi-inshi-5013': 'cheese',
        'syry-spetsialitety-5014': 'cheese', 'nabory-syriv-1470': 'cheese',
        'kovbasni-vyroby-i-m-iasni-delikatesy-4731': 'meat', 'ovochi-4808': 'vegetables',
        'khlib-ta-vypichka-5121': 'bakery', 'khlibobulochni-vyroby-5122': 'bakery', 'khlib-5139': 'bread',
        'krupy-4871': 'pantry', 'makaronni-vyroby-4883': 'pasta', 'makarony-4884': 'pasta',
        'boroshno-4888': 'flour', 'pshenychne-boroshno-4889': 'flour',
        'kava-chai-359': 'hot_drinks', 'kava-5110': 'coffee', 'chai-5126': 'tea',
        'kava-v-zernakh-5111': 'coffee', 'kava-v-kapsulakh-5112': 'coffee', 'kava-vlasnogo-obsmazhennia-5113': 'coffee',
        'kava-melena-5114': 'coffee', 'kava-rozchynna-5115': 'coffee', 'kava-u-stikakh-5116': 'coffee',
        'dlia-tvaryn-653': 'pets', 'dlia-kotiv-4710': 'pets', 'dlia-sobak-4714': 'pets',
        'korm-dlia-papug-i-ptakhiv-4720': 'pet_food', 'korm-dlia-gryzuniv-4724': 'pet_food',
        'napovniuvachi-i-kotiachi-tualety-4712': 'pet_supplies', 'napovniuvachi-i-pidstylka-dlia-ptakhiv-4722': 'pet_supplies',
        'aksesuary-ta-igrashky-dlia-ptakhiv-4721': 'pet_supplies',
    },
    # category_id з дерев stores-api.zakaz.ua/stores/{id}/categories/.
    # Товарна сторінка кореня може повертати сам корінь замість листка.
    'metro': {
        'for-animals-metro': 'pets',
        'for-cats-metro': 'cat_food', 'food-cat-metro': 'cat_food', 'cannes-for-cats-metro': 'cat_food',
        'cat-treats-metro': 'cat_food', 'for-kittens-metro': 'cat_food',
        'food-kittens-metro': 'cat_food', 'cannes-for-kittens-metro': 'cat_food',
        'for-dogs-metro': 'dog_food', 'food-dog-metro': 'dog_food', 'cannes-for-dogs-metro': 'dog_food',
        'dog-treats-metro': 'dog_food', 'for-puppies-metro': 'dog_food',
        'food-puppies-metro': 'dog_food', 'cannes-for-puppies-metro': 'dog_food',
        'filler-animals-metro': 'pet_supplies', 'accessories-animals-metro': 'pet_supplies',
        'toys-for-animals-metro': 'pet_supplies', 'pet-dishes-metro': 'pet_supplies',
        'cat-scratchers-metro': 'pet_supplies', 'cat-litter-box-metro': 'pet_supplies',
        'uht-milk-metro': 'milk', 'pasteurized-milk-metro': 'milk', 'sterilized-milk-metro': 'milk',
        'baked-milk-metro': 'milk', 'lactose-free-milk-metro': 'milk', 'vegetable-milk-metro': 'plant_milk',
        'condensed-milk-metro': 'condensed_milk', 'sour-cream-metro': 'sour_cream',
        'cream-metro': 'cream', 'pasteurized-cream-metro': 'cream', 'cream-la-carte-metro': 'cream',
        'whipped-cream-metro': 'cream', 'sweet-butter-metro': 'butter',
        'yogurt-metro': 'yogurt', 'yogurt-with-toppings-metro': 'yogurt', 'yogurt-without-topping-metro': 'yogurt',
        'milk-drinks-metro': 'dairy', 'beverage-milk-metro': 'dairy',
        'kefir-metro': 'fermented_dairy', 'ryazhenka-metro': 'fermented_dairy', 'ayran-metro': 'fermented_dairy',
        'cheese-metro': 'cheese', 'hard-cheese-metro': 'cheese', 'soft-blue-cheese-metro': 'cheese',
        'process-cheese-metro': 'processed_cheese', 'pickled-cheese-metro': 'brined_cheese',
        'cream-cheese-metro': 'cream_cheese', 'smoked-cheese-metro': 'cheese',
        'curd-metro': 'cottage_cheese', 'curd-without-additives-metro': 'cottage_cheese',
        'cottage-cheese-with-additives-metro': 'cottage_cheese', 'glazed-curds-metro': 'glazed_curds',
        'chicken-eggs-metro': 'eggs', 'quail-eggs-metro': 'eggs',
        'fresh-meat-metro': 'fresh_meat', 'pork-metro': 'fresh_meat', 'chicken-metro': 'fresh_meat',
        'beef-metro': 'fresh_meat', 'veal-metro': 'fresh_meat', 'turkey-metro': 'fresh_meat',
        'sausages-and-burgers-metro': 'meat', 'boiled-sausage-metro': 'sausage', 'smoked-sausage-metro': 'sausage',
        'dried-sausage-metro': 'sausage', 'liverwurst-metro': 'sausage', 'blood-sausage-metro': 'sausage',
        'sausages-and-frankfurters-metro': 'frankfurters', 'vienna-sausage-metro': 'frankfurters',
        'wieners-metro': 'frankfurters',
        'fish-and-seafood-metro': 'fish', 'fresh-fish-metro': 'fish', 'fish-metro': 'fish', 'seafood-metro': 'fish',
        'chilled-seafood-metro': 'fish', 'prepared-fish-metro': 'fish',
        'low-salted-fish-metro': 'lightly_salted_fish',
        'vegetables-metro': 'vegetables', 'fruits-metro': 'produce', 'citrus-metro': 'citrus',
        'bakery-metro': 'bakery', 'bakery-products-metro': 'bakery', 'bread-metro': 'bread', 'toast-bread-metro': 'bread',
        'packets-cereals-metro': 'pantry', 'pulses-and-grain-metro': 'pantry', 'buckwheat-metro': 'buckwheat',
        'rice-metro': 'rice', 'pasta-metro': 'pasta', 'spaghetti-metro': 'pasta', 'flour-metro': 'flour',
    },
    'novus': {
        'for-animals': 'pets',
        'for-cats': 'cat_food', 'food-cat': 'cat_food', 'cannes-for-cats': 'cat_food', 'cat-treats-novus': 'cat_food',
        'for-kittens': 'cat_food', 'food-kittens': 'cat_food', 'cannes-for-kittens': 'cat_food',
        'for-dogs': 'dog_food', 'food-dog': 'dog_food', 'cannes-for-dogs': 'dog_food', 'dog-treats': 'dog_food',
        'for-puppies': 'dog_food', 'food-puppies': 'dog_food', 'cannes-for-puppies': 'dog_food',
        'feed-for-birds-fish-other-novus': 'pet_food', 'for-rabbits': 'pet_food', 'for-birds': 'pet_food',
        'for-rodents': 'pet_food', 'filler-animals': 'pet_supplies', 'accessories-animals': 'pet_supplies',
        'uht-milk': 'milk', 'pasteurized-milk': 'milk', 'baked-milk': 'milk', 'lactose-free-milk-novus': 'milk',
        'coconut-milk': 'plant_milk', 'condensed-milk': 'condensed_milk', 'sour-cream': 'sour_cream',
        'cream': 'cream', 'pasteurized-cream': 'cream', 'cream-la-carte': 'cream', 'whipped-cream': 'cream',
        'sweet-butter': 'butter', 'yogurt': 'yogurt', 'yogurt-with-toppings-novus': 'yogurt',
        'yogurt-without-topping-novus': 'yogurt', 'milk-drinks': 'dairy', 'beverage-milk': 'dairy',
        'cheese': 'cheese', 'hard-cheese': 'cheese', 'process-cheese': 'processed_cheese',
        'soft-blue-cheese': 'cheese', 'pickled-cheese': 'brined_cheese', 'cream-cheese': 'cream_cheese',
        'smoked-cheese': 'cheese', 'curd-without-additives-novus': 'cottage_cheese',
        'cottage-cheese-with-additives-novus': 'cottage_cheese', 'sweet-curd': 'glazed_curds',
        'eggs': 'eggs', 'chicken-eggs-novus': 'eggs', 'quail-eggs': 'eggs', 'guinea-fowl-eggs-novus': 'eggs',
        'sausages-and-burgers': 'meat', 'smoked-sausage-novus': 'sausage', 'boiled-sausage-novus': 'sausage',
        'dried-sausage-novus': 'sausage', 'baked-sausage-novus': 'sausage', 'liverwurst-novus': 'sausage',
        'blood-sausage-novus': 'sausage', 'other-sausages': 'sausage',
        'fish-and-seafood-novus': 'fish', 'fresh-fish': 'fish', 'fish': 'fish', 'seafood': 'fish',
        'chilled-seafood': 'fish', 'prepared-fish': 'fish',
        'bakery': 'bakery', 'bakery-products-novus': 'bakery', 'own-bakery-novus': 'bakery',
        'packets-cereals': 'pantry', 'pulses-and-grain': 'pantry', 'buckwheat': 'buckwheat',
        'pasta': 'pasta', 'flour': 'flour',
    },
    # Номер групи Prom належить конкретному продавцю, не всьому маркетплейсу.
    'prom': {'3325549:94856908': 'tea'},
    'epicentr_online': {'3125': 'toilet_paper', '6280': 'canned_fish'},
    'rozetka': {
        'rybnye-konservy-i-moreprodukty/c4628075': 'canned_fish',
        'bumaga-tualetnaya/c4624983': 'toilet_paper',
        'food_for_cats/c1461212': 'cat_food', 'food_for_dogs/c1461202': 'dog_food',
        'sredstva-dlya-stirki4632103/c4632103': 'household',
    },
    'maudau': {
        # У moloko є сухі вершки й молочні напої: це не доказ питного молока.
        'moloko': 'dairy', 'chai-2': 'tea', 'tualetnyi-papir': 'toilet_paper',
        # Попри стару адресу, поточний заголовок і основна категорія — «Рибні консерви».
        'miasni-ta-rybni-konservy': 'canned_fish',
        'sukhyi-korm-dlia-kotiv': 'cat_food', 'sukhyi-korm-dlia-sobak': 'dog_food',
    },
}

PROVIDER_GROUPS = {chain: frozenset(codes.values()) for chain, codes in _PROVIDER_CATEGORIES.items()}

# Тут лише гілки з відомим охопленням. «Акції» й змішані корені не доводять категорії товару.
ROOT_COVERAGE = {
    **ZAKAZ_ROOT_COVERAGE,
    'prom': {'https://welvart.prom.ua/ua/g94856908-chaj': ('tea',)},
    'epicentr_online': {
        'tualetnaya-bumaga/fs/kilkist-v-upakovtsi-32': ('toilet_paper',),
        'rybnye-konservy': ('canned_fish',),
        'rybnye-konservy/fs/vyd-ryby-shprota': ('canned_fish',),
    },
    'rozetka': {section: (key,) for section, key in _PROVIDER_CATEGORIES['rozetka'].items()},
    'maudau': {
        'moloko': ('dairy',), 'chai-2': ('tea',), 'tualetnyi-papir': ('toilet_paper',),
        'miasni-ta-rybni-konservy': ('canned_fish',),
        # У вітрині котів є і позиція з основним розділом корму для собак.
        'sukhyi-korm-dlia-kotiv': ('cat_food', 'dog_food'), 'sukhyi-korm-dlia-sobak': ('dog_food',),
    },
    'atb': {
        '436-tovari-dlya-tvarin': ('pets',),
        '415-yapons-ka-kukhnya': ('japanese_food',),
    },
    'metro': {
        'for-animals-metro': ('pets',),
        'bakery-metro': ('bakery',),
        'fish-and-seafood-metro': ('fish',),
    },
    'novus': {
        'for-animals': ('pets',),
        'bakery': ('bakery',),
        'fish-and-seafood-novus': ('fish',),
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


def native_codes_for(chain: str, keys: frozenset[str]) -> frozenset[str]:
    mapping = _PROVIDER_CATEGORIES.get(chain, {})
    return frozenset(code for code, key in mapping.items() if key in keys)


def native_categories_for(keys: set[str]) -> dict[str, list[str]]:
    return {chain: [native for native, key in mapping.items() if key in keys]
            for chain, mapping in _PROVIDER_CATEGORIES.items()}
