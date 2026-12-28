"""Перевірені ID з публічних дерев stores-api.zakaz.ua/stores/{id}/categories/."""

_GROCERS = frozenset({
    'auchan', 'chudomarket', 'cosmos', 'ekomarket', 'epicentr', 'grono', 'ideal', 'kharkiv',
    'klass', 'megamarket', 'onde', 'tavriav', 'torba', 'ultramarket', 'vostorg', 'winetime', 'zaraz',
})
_PET_GROCERS = _GROCERS - {'winetime'}
_BAKERY_GROCERS = _GROCERS - {'chudomarket', 'grono', 'torba'}

# Кожна пара основи й суфікса була в дереві саме цієї мережі.
# Ця таблиця стискає перевірені ID, а не виводить ID для інших мереж чи майбутніх категорій.
# «Milk» включає рослинні напої, а «Hard and semi-hard cheese» доводить лише групу сирів.
_CATEGORY_ROWS = (
    ('milk', _GROCERS, 'pasteurized-milk uht-milk'),
    ('milk', _GROCERS - {'epicentr'}, 'baked-milk'),
    ('milk', _GROCERS - {'chudomarket', 'klass'}, 'lactose-free-milk'),
    ('milk', _GROCERS - {'ekomarket', 'grono', 'winetime'}, 'powder-milk'),
    ('milk', _GROCERS - {'grono', 'ideal', 'onde', 'torba', 'winetime'}, 'sterilized-milk'),
    ('milk', ('megamarket', 'ultramarket', 'zaraz'), 'goat-milk'),

    ('plant_milk', _GROCERS, 'vegetable-milk'),

    ('condensed_milk', _GROCERS, 'condensed-milk'),

    ('cream', _GROCERS, 'cream'),
    ('cream', ('auchan',), 'cream-la-carte dried-cream pasteurized-cream whipped-cream'),

    ('sour_cream', _GROCERS, 'sour-cream'),

    ('butter', _GROCERS, 'sweet-butter'),

    ('dairy', _GROCERS, 'dairy-free-food-and-drinks'),
    ('dairy', _GROCERS - {'megamarket', 'onde', 'ultramarket', 'winetime'}, 'curds-mass'),
    ('dairy', _GROCERS - {'ekomarket', 'ideal', 'tavriav', 'torba'}, 'ghee-butter'),
    ('dairy', _GROCERS - {'chudomarket', 'ideal', 'megamarket', 'torba', 'ultramarket'}, 'curd'),
    ('dairy', ('kharkiv', 'vostorg'), 'farm-milk-products'),

    ('yogurt', _GROCERS, 'yogurt yogurt-without-topping'),
    ('yogurt', _GROCERS - {'auchan'}, 'yogurt-with-toppings'),
    ('yogurt', ('auchan',), 'yogurt-with-topping'),

    ('fermented_dairy', _GROCERS, 'ayran kefir ryazhenka'),
    ('fermented_dairy', _GROCERS - {'epicentr', 'grono'}, 'beverage-milk'),
    ('fermented_dairy', ('megamarket', 'ultramarket', 'zaraz'), 'soured-milk'),

    ('cottage_cheese', _GROCERS, 'curd-without-additives'),
    ('cottage_cheese', _GROCERS - {'winetime'}, 'cottage-cheese-with-additives'),
    ('cottage_cheese', ('megamarket', 'ultramarket'), 'curd'),

    ('glazed_curds', _GROCERS, 'glazed-curds'),

    ('cheese', _GROCERS, 'hard-cheese'),
    ('cheese', ('alcohub', 'grono', 'okwine'), 'cheeses'),
    ('cheese', ('auchan',), 'smoked-cheese soft-blue-cheese'),

    ('soft_cheese', _GROCERS - {'auchan'}, 'soft-cheese'),

    ('brined_cheese', _GROCERS, 'pickled-cheese'),

    ('cream_cheese', _GROCERS, 'cream-cheese'),

    ('processed_cheese', _GROCERS, 'process-cheese'),

    ('eggs', _GROCERS, 'chicken-eggs eggs'),
    ('eggs', _GROCERS - {'cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg', 'zaraz'}, 'quail-eggs'),
    ('eggs', ('cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg'), 'other-eggs'),
    ('eggs', ('winetime',), 'guinea-fowl-eggs'),

    ('meat', _GROCERS, 'canned-meat delicatessen meat-delicatessen poultry-delicatessen'),
    ('meat', _GROCERS - {'auchan'}, 'meat-pate'),
    ('meat', _GROCERS - {'auchan', 'epicentr', 'grono'}, 'half-finished-meat'),
    ('meat',
     _GROCERS - {'cosmos', 'ekomarket', 'ideal', 'klass', 'tavriav', 'winetime'} | {'alcohub',
      'okwine'},
     'jamon'),
    ('meat', _GROCERS - {'ekomarket', 'epicentr', 'grono', 'onde'}, 'meat-barbecue'),
    ('meat', _GROCERS - {'ekomarket', 'epicentr', 'grono', 'klass'}, 'meat-in-marinade'),
    ('meat', _GROCERS - {'cosmos', 'ekomarket', 'grono', 'tavriav', 'torba'}, 'salitison'),
    ('meat', _GROCERS - {'chudomarket', 'ekomarket', 'epicentr', 'grono', 'tavriav'}, 'chilled-cutlets'),
    ('meat', _GROCERS - {'auchan', 'cosmos', 'ekomarket', 'epicentr', 'grono'}, 'chilled-sausages'),
    ('meat', _GROCERS - {'cosmos', 'ekomarket', 'ideal', 'klass', 'tavriav', 'winetime'},
     'bacon brisket carbonnade ham neck'),
    ('meat', _GROCERS - {'auchan', 'cosmos', 'ekomarket', 'ideal', 'tavriav', 'torba'}, 'sausages'),
    ('meat', _GROCERS - {'cosmos', 'ekomarket', 'epicentr', 'grono', 'kharkiv', 'onde', 'vostorg'},
     'chilled-kebab'),
    ('meat',
     _GROCERS - {'chudomarket', 'cosmos', 'ekomarket', 'ideal', 'klass', 'tavriav', 'torba',
      'winetime'},
     'basturma cold-boiled-pork'),
    ('meat', ('auchan', 'chudomarket', 'megamarket', 'onde', 'tavriav', 'torba', 'ultramarket', 'zaraz'),
     'meat-rolls'),
    ('meat', ('auchan', 'megamarket', 'onde', 'torba', 'ultramarket', 'winetime', 'zaraz'), 'meatballs'),
    ('meat', ('auchan', 'chudomarket', 'kharkiv', 'megamarket', 'ultramarket', 'vostorg'), 'gammon'),
    ('meat', ('auchan', 'klass', 'winetime'), 'sulze'),
    ('meat', ('epicentr', 'onde'), 'loin'),
    ('meat', ('grono', 'klass'), 'kabanos'),
    ('meat', ('megamarket', 'ultramarket'), 'smoked-lard'),
    ('meat', ('auchan',),
     'chilled-sausage chilled-semi-finished-products meat-appetizers meat-pates meatloaf '
     'own-smoking sausages-and-burgers'),

    ('fresh_meat', _GROCERS, 'chicken fresh-meat'),
    ('fresh_meat', _GROCERS - {'grono'}, 'beef pork turkey'),
    ('fresh_meat', _GROCERS - {'auchan', 'grono'}, 'offal-products'),
    ('fresh_meat', _GROCERS - {'ekomarket', 'grono', 'klass'}, 'lard'),
    ('fresh_meat', _GROCERS - {'auchan', 'ekomarket', 'grono'}, 'mincemeat'),
    ('fresh_meat', _GROCERS - {'ekomarket', 'epicentr', 'grono', 'ideal', 'kharkiv', 'klass', 'vostorg'},
     'duck'),
    ('fresh_meat',
     ('auchan', 'chudomarket', 'cosmos', 'ideal', 'megamarket', 'ultramarket', 'winetime', 'zaraz'),
     'quail'),
    ('fresh_meat',
     ('auchan', 'ideal', 'megamarket', 'onde', 'torba', 'ultramarket', 'winetime', 'zaraz'),
     'rabbit'),
    ('fresh_meat', ('auchan', 'megamarket', 'onde', 'ultramarket', 'winetime', 'zaraz'), 'lamb'),
    ('fresh_meat', ('cosmos', 'winetime'), 'soup-set'),
    ('fresh_meat', ('auchan',), 'other-fresh soup-sets stuffing veal'),
    ('fresh_meat', ('winetime',), 'goat'),

    ('sausage', _GROCERS, 'dried-sausage smoked-sausage'),
    ('sausage', _GROCERS - {'auchan'}, 'boiled-sausage'),
    ('sausage', _GROCERS - {'auchan', 'cosmos'}, 'other-sausages'),
    ('sausage', _GROCERS - {'ekomarket', 'grono', 'kharkiv', 'klass', 'tavriav', 'vostorg'},
     'baked-sausage'),
    ('sausage', _GROCERS - {'ekomarket', 'epicentr', 'grono', 'kharkiv', 'onde', 'vostorg', 'winetime'},
     'liverwurst'),
    ('sausage', ('auchan', 'chudomarket', 'klass', 'megamarket', 'ultramarket', 'zaraz'), 'blood-sausage'),
    ('sausage', ('cosmos', 'ekomarket', 'ideal', 'okwine', 'tavriav', 'torba'), 'sausages'),
    ('sausage', ('auchan',), 'sausage'),

    ('frankfurters', _GROCERS, 'sausages-and-frankfurters vienna-sausage'),
    ('frankfurters', _GROCERS - {'auchan'}, 'bockwurst-sausage'),
    ('frankfurters', ('auchan',), 'wieners'),

    ('fish', _GROCERS | {'alcohub', 'okwine'}, 'caviar'),
    ('canned_fish', _GROCERS | {'okwine'}, 'canned-fish'),
    ('lightly_salted_fish', _GROCERS, 'low-salted-fish'),
    ('fish', _GROCERS, 'marinated-fish seafood'),
    ('fish', _PET_GROCERS, 'fish-paste'),
    ('fish', _GROCERS - {'auchan'}, 'marinaded-seafoods'),
    ('fish', _GROCERS - {'grono', 'winetime'}, 'dried-fish'),
    ('fish', _GROCERS - {'ekomarket', 'grono'}, 'fresh-fish'),
    ('fish', _GROCERS - {'auchan', 'klass'}, 'frozen-seafood'),
    ('fish', _GROCERS - {'grono', 'kharkiv', 'vostorg'}, 'cold-smoked-fish'),
    ('fish', _GROCERS - {'ekomarket', 'grono', 'winetime'}, 'chilled-seafood'),
    ('fish', _GROCERS - {'auchan', 'grono', 'klass'}, 'frozen-fish'),
    ('fish', _GROCERS - {'grono', 'kharkiv', 'vostorg', 'winetime'}, 'hot-smoked-fish'),
    ('fish', ('cosmos', 'tavriav', 'torba', 'winetime'), 'chilled-caviar'),
    ('fish', ('cosmos', 'torba', 'winetime'), 'frozen-caviar'),
    ('fish', ('auchan', 'winetime'), 'fresh-seafood'),
    ('fish', ('kharkiv', 'vostorg'), 'smoked-fish'),
    ('fish', ('auchan',), 'fish frozen-mussles frozen-shrimps seafood-brined seafood-mix-and-octopus squid'),

    ('produce', _GROCERS, 'fruits'),
    ('produce', _GROCERS - {'auchan', 'klass'} | {'alcohub'}, 'berries'),
    ('produce', _GROCERS - {'auchan', 'ekomarket', 'winetime'} | {'alcohub'},
     'exotic-and-tropical-fruits grapes'),
    ('produce', _GROCERS - {'ekomarket', 'winetime', 'zaraz'}, 'pomegranate'),
    ('produce', _GROCERS - {'auchan', 'ekomarket', 'winetime'}, 'apples bananas pears'),
    ('produce', _GROCERS - {'auchan', 'ekomarket', 'klass', 'winetime'}, 'peaches-apricot-plums'),
    ('produce', _GROCERS - {'ekomarket', 'ideal', 'klass', 'torba', 'winetime'}, 'fresh-persimmon'),
    ('produce',
     _GROCERS - {'auchan', 'cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg', 'winetime'},
     'melons'),
    ('produce',
     ('auchan', 'chudomarket', 'epicentr', 'grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'),
     'fresh-kivi'),
    ('produce', ('auchan', 'chudomarket', 'epicentr', 'grono', 'megamarket', 'ultramarket', 'zaraz'),
     'fresh-pineapple'),
    ('produce', ('chudomarket', 'epicentr', 'grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'),
     'apricots-cherry-plums'),
    ('produce', ('auchan', 'grono', 'onde', 'ultramarket'), 'cherry-merry'),
    ('produce', ('cosmos', 'kharkiv', 'tavriav', 'vostorg'), 'watermelon-melon'),
    ('produce', ('alcohub',), 'fruits-and-vegetables'),
    ('produce', ('auchan',),
     'avocado chestnuts-tamarind exotic-fruits fresh-apples fresh-apricots fresh-bananas '
     'fresh-berries-group fresh-grapes fresh-mango fresh-peaches fresh-pears fresh-physalis '
     'fresh-plums nectarine quince watermelons-melons'),

    ('vegetables', _GROCERS, 'vegetables'),
    ('vegetables', _GROCERS - {'ekomarket', 'winetime'}, 'fresh-cabbage tomatoes'),
    ('vegetables', _GROCERS - {'auchan', 'ekomarket', 'winetime'}, 'cucumbers onion-and-garlic potato'),
    ('vegetables', _GROCERS - {'auchan', 'ekomarket', 'klass', 'tavriav', 'winetime'}, 'corn'),
    ('vegetables', _GROCERS - {'auchan', 'ekomarket', 'kharkiv', 'vostorg', 'winetime'},
     'carrot eggplant-and-pepper zucchini-pumpkin'),
    ('vegetables', _GROCERS - {'auchan', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg', 'winetime'}, 'ginge'),
    ('vegetables',
     ('auchan', 'chudomarket', 'epicentr', 'grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'),
     'bell-pepper celery-root pumpkin-fresh'),
    ('vegetables',
     ('chudomarket', 'epicentr', 'grono', 'kharkiv', 'megamarket', 'onde', 'ultramarket', 'zaraz'),
     'radish'),
    ('vegetables',
     ('chudomarket', 'kharkiv', 'megamarket', 'onde', 'tavriav', 'ultramarket', 'vostorg', 'zaraz'),
     'asparagus'),
    ('vegetables', ('chudomarket', 'epicentr', 'grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'),
     'avocado'),
    ('vegetables', ('megamarket', 'onde', 'ultramarket', 'zaraz'), 'fennel-and-artichoke'),
    ('vegetables', ('kharkiv', 'tavriav', 'vostorg'), 'ginger'),
    ('vegetables', ('megamarket', 'ultramarket', 'zaraz'), 'chestnuts'),
    ('vegetables', ('chudomarket', 'onde'), 'fresh-green-peas'),
    ('vegetables', ('kharkiv', 'vostorg'), 'carrot-and-beet celery eggplant-and-zucchini pepper'),
    ('vegetables', ('auchan',),
     'beet carrots chicory-fresh fresh-asparagus fresh-beans fresh-corn fresh-courgettes '
     'fresh-cucumbers fresh-eggplant fresh-ginger fresh-potatoes fresh-radish garlic onions '
     'parsnip zucchini'),

    ('citrus', _GROCERS - {'ekomarket', 'winetime'}, 'citrus'),

    ('bakery', _GROCERS | {'alcohub'}, 'crisp-bread'),
    ('bakery', _GROCERS, 'bagels bakery-products lavash'),
    ('bakery', _GROCERS - {'auchan', 'winetime'}, 'blind-baking-tartlets'),
    ('bakery', _BAKERY_GROCERS, 'bakery'),
    ('bakery', _GROCERS - {'chudomarket', 'grono', 'torba', 'winetime'}, 'own-bakery'),
    ('bakery', _GROCERS - {'auchan', 'ekomarket', 'epicentr', 'winetime'}, 'own-bread-and-bakery-products'),
    ('bakery',
     _GROCERS - {'auchan', 'chudomarket', 'cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg',
      'winetime'} | {'alcohub'},
     'breadsticks'),
    ('bakery', ('auchan', 'ekomarket', 'ideal', 'kharkiv', 'ultramarket', 'vostorg', 'zaraz'),
     'easter-cake'),
    ('bakery', ('cosmos', 'ekomarket', 'okwine', 'tavriav', 'winetime'), 'crispbread'),
    ('bakery', ('auchan',), 'bread-own-bakery grissini wheat-bread-and-shortcake'),

    ('bread', _GROCERS, 'bread toast-bread'),
    ('bread', _PET_GROCERS, 'loaves'),
    ('bread', ('auchan', 'epicentr', 'megamarket', 'torba', 'winetime'), 'baguette'),
    ('bread', ('auchan', 'torba', 'winetime'), 'ciabatta'),

    ('pantry', _GROCERS,
     'bulhur corn-groats cuscus home-baking lentil oat-groats oatmeal oil-and-vinegar pea '
     'pulses-and-grain salt semolina wheat-groats yeast'),
    ('pantry', _GROCERS - {'onde'}, 'pearl-groats'),
    ('pantry', _GROCERS - {'epicentr'}, 'barley-groats'),
    ('pantry', _GROCERS - {'ekomarket'}, 'other-cereals'),
    ('pantry', _GROCERS - {'auchan'}, 'baking-soda-and-starch sugar'),
    ('pantry', _GROCERS - {'cosmos', 'ekomarket'}, 'cereals-beans'),
    ('pantry', _GROCERS - {'ekomarket', 'kharkiv', 'vostorg'}, 'chickpeas'),
    ('pantry',
     _GROCERS - {'cosmos', 'ekomarket', 'ideal', 'kharkiv', 'klass', 'tavriav', 'torba', 'vostorg'},
     'quinoa'),
    ('pantry',
     _GROCERS - {'auchan', 'cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg', 'winetime', 'zaraz'},
     'breakfast-cereals-and-flakes'),
    ('pantry', ('chudomarket', 'epicentr', 'grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'), 'chia'),
    ('pantry', ('cosmos', 'ekomarket', 'kharkiv', 'tavriav', 'vostorg', 'winetime', 'zaraz'),
     'breakfast-cereals-and-porridge'),
    ('pantry', ('grono', 'megamarket', 'onde', 'ultramarket', 'zaraz'), 'spelt'),
    ('pantry', ('grono', 'onde'), 'amaranth'),
    ('pantry', ('auchan',), 'porridge-and-muesli sugar-and-sweetener'),
    ('pantry', ('ekomarket',), 'beans'),
    ('pantry', ('winetime',), 'spelta'),

    ('rice', _GROCERS, 'rice'),
    ('rice', ('auchan',), 'rice-for-sushi'),

    ('buckwheat', _GROCERS, 'buckwheat'),

    ('pasta', _GROCERS | {'okwine'}, 'pasta'),
    ('pasta', _GROCERS, 'shaped-pasta spaghetti vermicelli'),
    ('pasta', _GROCERS - {'ekomarket'}, 'lasagna-and-baking-pasta'),

    ('flour', _GROCERS, 'flour'),

    ('honey', _GROCERS, 'honey'),

    ('japanese_food', ('auchan',), 'ginger-wasabi-for-sushi nori-seaweed-for-sushi'),

    ('hot_drinks', _GROCERS | {'okwine'}, 'cocoa'),
    ('hot_drinks', _GROCERS - {'auchan'}, 'cocoa-and-coffee-drinks'),
    ('hot_drinks', _GROCERS - {'grono', 'winetime'}, 'drink-chicory'),
    ('hot_drinks', ('auchan',), 'cocoa-drinks'),

    ('tea', _GROCERS | {'okwine'}, 'loose-tea tea tea-bags'),
    ('tea', _PET_GROCERS, 'concentrated-tea'),
    ('tea',
     _GROCERS - {'cosmos', 'ekomarket', 'epicentr', 'onde', 'tavriav', 'torba', 'vostorg', 'winetime'},
     'bulk-tea'),

    ('coffee', _GROCERS | {'okwine'}, 'coffee-bean'),
    ('coffee', _GROCERS, 'instant-coffee'),
    ('coffee', _GROCERS - {'auchan'} | {'okwine'}, 'ground-coffee'),
    ('coffee', _GROCERS - {'tavriav', 'torba'}, 'drip-coffee'),
    ('coffee', _GROCERS - {'auchan', 'winetime'}, 'coffee-drinks'),
    ('coffee', _GROCERS - {'auchan', 'ekomarket'}, 'coffee-capsules'),
    ('coffee',
     _GROCERS - {'auchan', 'chudomarket', 'kharkiv', 'megamarket', 'onde', 'ultramarket',
      'vostorg', 'zaraz'} | {'okwine'},
     'coffee'),
    ('coffee', ('auchan',), 'capsule-coffee coffee-drink coffee-ground'),

    ('household', _GROCERS,
     'cleaning-napkins for-washing for-washing-dishes gloves-for-cleaning paper-goods'),
    ('household', _PET_GROCERS, 'toilet-blocks'),
    ('household', _GROCERS - {'chudomarket'}, 'cleaners-for-household-appliances'),
    ('household', _GROCERS - {'auchan'}, 'air-fresheners chemicals cleaning-products'),
    ('household', _GROCERS - {'auchan', 'winetime'}, 'mops-brushes'),
    ('household', ('auchan', 'chudomarket', 'epicentr', 'grono', 'klass', 'onde'),
     'household-cleaning-products'),
    ('household', ('auchan',), 'for-cleaning freshener household-chemicals'),

    ('toilet_paper', _GROCERS, 'toilet-paper'),
    ('toilet_paper', _GROCERS - {'ideal'}, 'toilet-paper-rolls wet-toilet-paper'),

    ('pets', _PET_GROCERS, 'care-for-animals for-animals'),
    ('pets', _GROCERS - {'chudomarket', 'ekomarket', 'ideal', 'klass', 'onde', 'torba', 'winetime'},
     'shampoo-for-pets'),
    ('pets', ('auchan', 'cosmos', 'epicentr', 'grono', 'megamarket', 'ultramarket', 'zaraz'),
     'veterinary-drugs'),
    ('pets', ('auchan', 'cosmos', 'epicentr', 'grono', 'tavriav'), 'furminator'),
    ('pets', ('auchan', 'epicentr', 'megamarket', 'ultramarket', 'zaraz'),
     'antiparasitic-collar pet-toiletries'),
    ('pets', ('cosmos', 'epicentr', 'grono'), 'pet-toothbrushes'),
    ('pets', ('cosmos', 'epicentr', 'tavriav'), 'pet-ears-and-eyes'),
    ('pets', ('epicentr', 'masterzoo'), 'aquarium-care-products fishkeeping'),
    ('pets', ('auchan',), 'pet-paws-and-noses'),
    ('pets', ('biotus',), 'pet-supplement'),
    ('pets', ('masterzoo',),
     'analgesic-for-cats analgesic-for-dogs bird-vitamins birds care-products-for-aquarium '
     'care-products-for-ponds cat-calming-products cat-dental-care cat-dewormer cat-ear-care '
     'cat-eye-care cat-hygiene cat-kits cat-medications cat-reproductive-control '
     'cat-shampoo cat-special-means cat-vitamins cats cream-balm-for-cats dog-calming-products '
     'dog-deodorant dog-dewormer dog-diaper-liners dog-ear-care dog-eye-care dog-hygiene dog-kits '
     'dog-medications dog-reproductive-control dog-shampoo dog-special-means dog-vitamins dogs '
     'dry-cat-shampoo flea-collar-for-cats flea-collar-for-dogs flea-drops-for-cats '
     'flea-drops-for-dogs medication-for-cats medication-for-dogs nail-clippers-for-rodents '
     'perfume-for-cats perfume-for-dogs powder-for-cats reptile-food-supplements '
     'reptile-supplements rodent-care-hygiene rodent-combs rodent-shampoo rodent-supplies rodents '
     'smart-products-for-cats smart-products-for-dogs terrarium tick-tablets-for-cats '
     'tick-tablets-for-dogs toothbrush-for-cats toothbrush-for-dog toothpaste-for-dog '
     'vet-collar-for-cats vet-collar-for-dogs vitamins-for-rodents'),

    ('pet_food', _GROCERS - {'ekomarket', 'onde', 'winetime'}, 'feed-for-birds-fish-other'),
    ('pet_food', ('auchan',), 'feed-for-fish for-birds for-rodents mince-for-animals'),
    ('pet_food', ('masterzoo',),
     'bird-food bird-treats dry-reptile-food fish-food rodent-food rodent-treats'),

    ('cat_food', _GROCERS - {'onde', 'winetime'} | {'masterzoo'}, 'cat-treats'),
    ('cat_food', _PET_GROCERS, 'cannes-for-cats food-cat'),
    ('cat_food', _GROCERS - {'auchan', 'winetime'} | {'masterzoo'}, 'cat-food'),
    ('cat_food', ('auchan',), 'cannes-for-kittens food-kittens for-cats for-kittens'),
    ('cat_food', ('masterzoo',),
     'cat-milk-replacers cat-sticks-treats dry-cat-food dry-wet-cat-food paste-for-cats '
     'pate-for-cats premium-cat-food snacks-for-cats soup-for-cats wet-cat-food'),

    ('dog_food', _GROCERS - {'winetime'} | {'masterzoo'}, 'dog-treats'),
    ('dog_food', _PET_GROCERS, 'cannes-for-dogs'),
    ('dog_food', _GROCERS - {'auchan', 'winetime'} | {'masterzoo'}, 'dog-food'),
    ('dog_food', _GROCERS - {'torba', 'winetime'}, 'food-dog'),
    ('dog_food', ('auchan',), 'cannes-for-puppies food-puppies for-dogs for-puppies'),
    ('dog_food', ('masterzoo',),
     'cookies-for-dogs dog-chew-bones dog-milk-replacers dried-dog-treats dry-dog-food '
     'dry-wet-dog-food paste-for-dogs pate-for-dogs premium-dog-food snacks-for-dogs soup-for-dogs '
     'wet-dog-food'),

    ('pet_supplies', _GROCERS - {'onde', 'winetime'}, 'accessories-animals'),
    ('pet_supplies', _GROCERS - {'auchan', 'winetime'}, 'pets-litter'),
    ('pet_supplies',
     _GROCERS - {'chudomarket', 'ekomarket', 'ideal', 'klass', 'onde', 'torba', 'winetime'},
     'toys-for-animals'),
    ('pet_supplies',
     ('auchan', 'cosmos', 'epicentr', 'grono', 'megamarket', 'tavriav', 'ultramarket', 'zaraz'),
     'collars-leashes-muzzles'),
    ('pet_supplies',
     ('auchan', 'cosmos', 'epicentr', 'kharkiv', 'megamarket', 'ultramarket', 'vostorg', 'zaraz'),
     'cat-litter-box'),
    ('pet_supplies', ('auchan', 'cosmos', 'epicentr', 'grono', 'tavriav', 'ultramarket'), 'pet-dishes'),
    ('pet_supplies', ('cosmos', 'epicentr', 'megamarket', 'ultramarket', 'zaraz'), 'pet-clothing'),
    ('pet_supplies', ('auchan', 'epicentr', 'ultramarket', 'zaraz'), 'pet-walking-accessories'),
    ('pet_supplies', ('auchan', 'cosmos', 'epicentr'), 'pet-beds'),
    ('pet_supplies', ('auchan', 'epicentr', 'ultramarket'), 'pet-carriers'),
    ('pet_supplies', ('epicentr', 'kharkiv', 'vostorg'), 'cage-accessories'),
    ('pet_supplies', ('auchan', 'epicentr'), 'cat-scratchers'),
    ('pet_supplies', ('epicentr', 'masterzoo'), 'aquarium-accessories aquarium-decorations aquariums'),
    ('pet_supplies', ('auchan',), 'filler-animals'),
    ('pet_supplies', ('epicentr',), 'birds-and-rodent-cages'),
    ('pet_supplies', ('masterzoo',),
     'air-sprayer anti-scratch-for-cats aquarium aquarium-caves aquarium-cleaning-scraper '
     'aquarium-compressor aquarium-driftwood aquarium-external-filter aquarium-filter-cartridge '
     'aquarium-filter-filler aquarium-hood aquarium-internal-filter aquarium-kit aquarium-lamp '
     'aquarium-lighting aquarium-liner aquarium-net aquarium-plants aquarium-power-supply '
     'aquarium-pump-accessories aquarium-sand aquarium-set aquarium-soil aquarium-sponge '
     'aquarium-stand aquarium-stands-trays aquarium-stones aquarium-substrate aquarium-supplies '
     'aquarium-thermometer aquariums-compressors aquariums-filters aquariums-heaters '
     'aquariums-pumps aquariums-soils-substrates automatic-cat-feeder automatic-cat-waterer '
     'balls-for-cats balls-for-dogs battery-powered-air-pumps bird-cages bird-drinker '
     'bird-equipment bird-feeders bird-feeders-drinkers bird-houses bird-litter bird-perches '
     'bird-toys car-seat-for-cats cat-accessories cat-address cat-backpack cat-beds cat-blanket '
     'cat-bowl-mat cat-bowls cat-bowls-on-stand cat-brushes cat-carrier-bag cat-carrier-mats '
     'cat-carriers cat-clothes cat-collar cat-cushions cat-dishes cat-feeding-mats '
     'cat-food-storage-container cat-fountains cat-gear cat-grooming-scissors cat-harness '
     'cat-houses cat-kennel cat-laser-pointer cat-leashes cat-litter cat-litter-bags cat-litter-mats '
     'cat-mattresses cat-nail-clippers cat-odor-removers cat-scratching-posts cat-slow-feeders '
     'cat-toilet cat-toilets-accessories cat-toys chameleon-terrarium christmas-clothes-for-cats '
     'complexes-for-cats dog-accessories dog-auto-feeders dog-auto-water-bowl dog-bag-containers '
     'dog-beds dog-blankets dog-bowl-mats dog-bowls dog-bowls-for-walking dog-bowls-on-stand '
     'dog-brush-mitt dog-cages dog-car-seat dog-cardigan dog-carrier-backpack dog-carrier-bag '
     'dog-carriers dog-christmas-clothes dog-clicker dog-clipper dog-clothes dog-collar dog-comb '
     'dog-costumes dog-cushions dog-diapers dog-diapers-toilet dog-dishes dog-food-containers '
     'dog-gear dog-hats dog-kennel dog-leashes dog-mattresses dog-muzzles dog-nail-clippers '
     'dog-pads dog-paw-cleaner dog-pendants-address dog-raincoats dog-shirts dog-shoes '
     'dog-slow-feeders dog-sofas dog-toilet dog-toys dog-treat-bags dog-waste-bags dog-water-bowl '
     'dog-whistle frisbee-for-dogs furminator-fod-dogs furminator-for-cats '
     'hygienic-litters-for-reptiles iguana-terrarium litter-for-rodents luminous-dog-collar '
     'magnetic-window-cleaner mat-splitter-for-cats mat-splitter-for-dogs mice-for-cats '
     'reptile-decorations-feeders reptile-equipment rodent-bed rodent-bowl rodent-cages '
     'rodent-carrier rodent-drinker rodent-equipment rodent-feeder rodent-feeders rodent-house '
     'rodent-ladder rodent-pool rodent-toilet rodent-toys rodent-tunnel rodent-wheel '
     'ropes-for-dogs slicker-brush-for-cats snail-terrarium-faunarium snake-terrarium-faunarium '
     'soft-toys-for-cats soft-toys-for-dogs soil-cleaner spatulas-for-cats '
     'spiders-terrarium-faunarium sweater-for-cats teasers-for-cats terrarium-decoration '
     'terrarium-drinkers terrarium-feeders terrarium-lamps terrariums-faunariums '
     'terrestrial-turtle-terrarium toilets-litter-for-rodents uvlamp-for-birds winter-dog-clothes'),
)


def _categories() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {
        chain: {} for chain in sorted(_GROCERS | {'alcohub', 'biotus', 'masterzoo', 'okwine'})
    }
    for key, chains, ids in _CATEGORY_ROWS:
        bases = ids.split()
        for chain in chains:
            categories = result[chain]
            for base in bases:
                categories[f'{base}-{chain}'] = key
    # Ці фактичні ID не мають суфікса своєї мережі.
    result['zaraz']['quail-eggs-zakaz'] = 'eggs'
    result['masterzoo']['flexi-leash-for-dogs'] = 'pet_supplies'
    return result


ZAKAZ_CATEGORIES: dict[str, dict[str, str]] = _categories()

# Коренями вважаємо лише верхній рівень з однозначним охопленням, не «Акції» чи змішані гілки.
ZAKAZ_ROOT_COVERAGE: dict[str, dict[str, tuple[str, ...]]] = {
    chain: {
        **({f'for-animals-{chain}': ('pets',)} if chain in _PET_GROCERS else {}),
        **({f'bakery-{chain}': ('bakery',)} if chain in _BAKERY_GROCERS else {}),
    }
    for chain in sorted(_PET_GROCERS | _BAKERY_GROCERS)
}
ZAKAZ_ROOT_COVERAGE['biotus'] = {'pet-supplement-biotus': ('pets',)}
ZAKAZ_ROOT_COVERAGE['masterzoo'] = dict.fromkeys((
    'dogs-masterzoo', 'cats-masterzoo', 'birds-masterzoo', 'rodents-masterzoo',
    'fishkeeping-masterzoo', 'terrarium-masterzoo',
), ('pets',))
