"""Відповідності з карток вітрини АТБ. Це не перелік усіх товарів магазину."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class _Section:
    category_id: str
    categories: dict[str, str]
    parent: str | None = None


# Шлях з меню → data-cat форми → data-category картки → категорія радара.
# Спільні позначки («Корм», «Крупи») не доводять підкатегорію; не вгадуємо її з назви.
ATB_SECTIONS = {
    'molocni-produkti-ta-ajca': _Section('585', {
        'Молоко': 'milk', 'Згущене молоко': 'condensed_milk', 'Вершки': 'cream', 'Сметана': 'sour_cream',
        'Йогурти': 'yogurt', 'Кисломолочні напої': 'fermented_dairy', 'Сирки глазуровані': 'glazed_curds',
        'Сир кисломолочний': 'cottage_cheese', 'Дитяча молочна продукція': 'baby_dairy',
        'Яйця курячі/перепелині': 'eggs',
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
        'Майонез': 'pantry', 'Їжа швидкого приготування': 'pantry', 'Макаронні вироби': 'pasta',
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
    # Підрозділи: шлях чинний лише всередині зазначеного батька у меню філії.
    '291-tualetniy-papir': _Section('291', {'Туалетний папір': 'toilet_paper'}, '290-gigiena-i-kosmetika'),
    '348-makaronni-virobi': _Section('348', {'Макаронні вироби': 'pasta'}, '285-bakaliya'),
    '381-yaytsya-kuryachi-perepelini': _Section('381', {'Яйця курячі/перепелині': 'eggs'}, 'molocni-produkti-ta-ajca'),
    '398-moloko': _Section('398', {'Молоко': 'milk'}, 'molocni-produkti-ta-ajca'),
    '437-korm': _Section('437', {'Корм': 'pet_food'}, '436-tovari-dlya-tvarin'),
    '449-napovnyuvach': _Section('449', {'Наповнювач': 'pet_supplies'}, '436-tovari-dlya-tvarin'),
    '433-siri-tverdi': _Section('433', {'Сири тверді': 'hard_cheese'}, 'siri'),
    '318-chay': _Section('318', {'Чай': 'tea'}, 'kava-caj'),
}
