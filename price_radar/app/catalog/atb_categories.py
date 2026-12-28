"""Відповідності з карток вітрини АТБ. Це не перелік усіх товарів магазину."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class _Section:
    category_id: str
    categories: dict[str, str]


# Шлях з меню → data-cat форми → data-category картки → категорія радара.
# Спільні позначки («Корм», «Крупи») не доводять підкатегорію; не вгадуємо її з назви.
ATB_SECTIONS = {
    'molocni-produkti-ta-ajca': _Section('585', {
        'Молоко': 'milk', 'Згущене молоко': 'condensed_milk', 'Вершки': 'cream', 'Сметана': 'sour_cream',
        'Йогурти': 'yogurt', 'Кисломолочні напої': 'fermented_dairy', 'Сирки глазуровані': 'glazed_curds',
        'Сир кисломолочний': 'cottage_cheese', 'Дитяча молочна продукція': 'baby_dairy',
    }),
    '415-yapons-ka-kukhnya': _Section('415', {
        'Норі і Паніровка': 'japanese_food', 'Васабі, Імбир, Оцет': 'japanese_food',
    }),
    'siri': _Section('591', {
        "Сири м'які": 'soft_cheese', 'Сири плавлені': 'processed_cheese', 'Сири тверді': 'hard_cheese',
    }),
    '360-kovbasa-i-m-yasni-delikatesi': _Section('360', {
        'Ковбаса': 'sausage', 'Сосиски, сардельки': 'frankfurters',
        "Інші м'ясні вироби": 'meat', 'Нарізки та делікатеси': 'meat',
    }),
    '436-tovari-dlya-tvarin': _Section('436', {'Корм': 'pet_food', 'Наповнювач': 'pet_supplies'}),
    '287-ovochi-ta-frukti': _Section('287', {'Фрукти, ягоди': 'produce', 'Овочі': 'vegetables'}),
    '285-bakaliya': _Section('285', {
        'Крупи': 'pantry', 'Борошно': 'flour', 'Цукор': 'pantry', 'Сухі сніданки': 'pantry',
        'Олія та Оцет': 'pantry', 'Соуси, кетчупи': 'pantry', 'Приправи та маринади': 'pantry',
        'Майонез': 'pantry', 'Їжа швидкого приготування': 'pantry',
    }),
    'maso': _Section('587', {"М'ясо охолоджене": 'fresh_meat', "М'ясні напівфабрикати": 'meat'}),
    '353-riba-i-moreprodukti': _Section('353', {
        'Риба': 'fish', 'Рибна нарізка': 'fish', 'Морепродукти': 'fish', 'Ікра та рибна паста': 'fish',
    }),
    '325-khlibobulochni-virobi': _Section('325', {
        'Хліб': 'bread', 'Батон': 'bread', 'Лаваш': 'bread', 'Хлібці': 'bakery',
        'Сушка та сухарі': 'bakery', 'Гаряча випічка': 'bakery', 'Булочні, листкові вироби': 'bakery',
    }),
    'kava-caj': _Section('563', {'Чай': 'tea'}),
}
