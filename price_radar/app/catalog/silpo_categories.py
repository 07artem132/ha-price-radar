"""Перевірені розділи Сільпо та коди карток. Розділ запиту не визначає групу товару."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class _Section:
    group: str
    children: tuple[str, ...] = ()
    neighbours: tuple[str, ...] = ()


_LACTOSE_FREE = 'bezlaktozna-molochna-produktsiia-5000'
_EXTRA_DAIRY = (_LACTOSE_FREE, 'proteinova-molochna-produktsiia-5656')

# Лише цілі піддерева з однією групою можна читати разом із нащадками.
# neighbours допустимі у відповіді, але не отримують group замість власного sectionSlug.
SILPO_SECTIONS = {
    'kovbasy-4735': _Section('sausage', children=(
        'varena-kovbasa-4736', 'kopchena-kovbasa-4737', 'syrov-ialena-syrokopchena-kovbasa-4738',
        'zapechena-kovbasa-4739', 'krov-ianka-i-liverna-kovbasa-4740', 'kovbasky-4741',
    )),
    'sosysky-i-sardelky-4732': _Section('frankfurters', children=('sosysky-4733', 'sardelky-4734')),
    'yaitsia-528': _Section('eggs', children=(
        'kuriachi-iaitsia-4977', 'perepelyni-iaitsia-4978', 'yaitsia-inshykh-ptakhiv-4979',
    )),
    'moloko-253': _Section('milk', neighbours=_EXTRA_DAIRY),
    'yogurty-245': _Section('yogurt', neighbours=_EXTRA_DAIRY),
    'syr-kyslomolochnyi-4988': _Section('cottage_cheese', neighbours=(_LACTOSE_FREE,)),
    'smetana-4376': _Section('sour_cream', neighbours=(_LACTOSE_FREE,)),
    'kefir-riazhanka-airan-4984': _Section('fermented_dairy', neighbours=(_LACTOSE_FREE,)),
    'vytrymani-parmezan-gauda-chedder-inshi-5011': _Section('hard_cheese'),
    'krem-syry-5005': _Section('cream_cheese'),
    'syry-plavleni-5007': _Section('processed_cheese'),
    'vershky-257': _Section('cream'),
    'maslo-4980': _Section('butter'),
    'rybna-4912': _Section('canned_fish'),
    'slabosolena-ryba-4441': _Section('lightly_salted_fish', neighbours=('preservy-rybni-4444',)),
    'med-4922': _Section('honey'),
    'grechka-4872': _Section('buckwheat'),
    'rys-4873': _Section('rice'),
    'tualetnyi-papir-4612': _Section('toilet_paper'),
    'korm-dlia-kotiv-4711': _Section('cat_food'),
    'korm-dlia-sobak-4715': _Section('dog_food'),
}

DIRECT_GROUPS = {code: section.group for root, section in SILPO_SECTIONS.items()
                 for code in (root, *section.children)}
_FAMILIES = tuple(frozenset((root, *section.children)) for root, section in SILPO_SECTIONS.items() if section.children)


def direct_selection(codes: frozenset[str]) -> bool:
    """Неповний набір дочірніх кодів не дає дозволу на весь батьківський список."""
    return (bool(codes) and codes <= DIRECT_GROUPS.keys()
            and all(family.isdisjoint(codes) or family.issubset(codes) for family in _FAMILIES))
