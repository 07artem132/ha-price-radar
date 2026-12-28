## Context

Проєкт з нуля (порожній репозиторій). Цільове середовище — Home Assistant OS/Supervised з add-on'ами (`amd64`: HA автора працює на x86; `aarch64`/Raspberry Pi — follow-up окремою зміною, тому код не має залежати від архітектури). Шаблон структури й конвенцій — репозиторій автора `07artem132/ha-dtek-dnem`: add-on на aiohttp віддає JSON, а сам кладе інтеграцію в `/config/custom_components`, публікує Supervisor discovery і просить перезапуск через persistent notification + Repairs.

Перевірені (2026-12-15) джерела даних, усі без авторизації:

| Джерело | Що дає | Обмеження |
|---|---|---|
| `stores-api.zakaz.ua` | 72 магазини (Metro, Auchan, Novus, Eko, MegaMarket, Таврія В…) з координатами; пошук, товар за EAN, категорії, `/products/promotion/`; ціни в копійках, `discount.old_price`, `weight`, `unit` | Лише ~13 великих міст (39 магазинів у Києві) |
| `avrora.ua` (CS-Cart, HTML + XHR) | Пошук `index.php?dispatch=products.search&q=`; картки `ty-grid-list__item` з `data-product-id`, `sec_discounted_price_<id>` (ціна), `sec_list_price_<id>` (стара), мітка `-N%`, фото `images.avrora.ua`; місто `rescarriers.get_city_list`, магазини міста з координатами `rescarriers.get_stores`; наявність по магазинах `products.popup_get_item_in_shops&product_code=&city_id=` («В наявності» / «Закінчується») | Ціни однакові по всій мережі (34 спільні товари у двох містах — 0 розбіжностей), від магазину залежить лише наявність; цілі гривні; `product_code` є лише на сторінці товару (`"sku"`); асортимент переважно непродовольчий |
| `varus.ua` (Vue Storefront) | Пошук `api.multisearch.io/?id=12138&query=&key=…&fields=id` (публічний ключ із фронтенду сайту) → id; товари `/api/catalog/vue_storefront_catalog_2/product_v2/_search` з фільтром `id in […]`; міста `tms_city` (28, з координатами), магазини `tms_shop?city_id=` (координати, `delivery_methods`), ціна й залишок магазину в `sqpp_data_<shop.id>` (`price`, `special_price`, `special_price_discount`, `special_price_from/to_date`, `qty`, `in_stock`) | Ціни відрізняються по магазинах (Varto гречка 1 кг: регіон — 109.90 акція, конкретний магазин — 124.00); пошук через сторонній сервіс multisearch |
| `api.eva.ua/v1/ua/api` + `search.eva.ua` (JSON) | Пошук `search.eva.ua/?id=10779&query=&lang=uk` (multisearch, як у Varus; з `limit` — `items` з `id`, `name`, `price`, `url`, `picture`) → id; товар `products/<id>` (`price` — стара, `final_price`/`special_price` — поточна, `discount_percent`, `special_from_date/to_date`, `stock.is_in_stock`/`qty`, `sku`, `brand`, `url_key`, `image`, «Об'єм» у `specifications`); місто — `checkout/settlements/<назва>` (`ref` Нової Пошти), магазини міста з координатами `stockists/<ref>` (`own_delivery`); умови самовивозу `products/<id>/shipping-info/<ref>?qty=1` (`«Точки видачі EVA.UA»`: 69 ₴, безкоштовно від 499 ₴) | Сайт `eva.ua` за Cloudflare (403 без браузера), але JSON API — ні: з `Origin/Referer: https://eva.ua` відповідає 200 без перевірок (перевірено 2026-12-15; корінь `api.eva.ua/` віддає жартівливий 418). Ціна й залишок — інтернет-магазину, однакові для всіх магазинів; немає EAN; переважно косметика й побутова хімія; самовивіз = онлайн-замовлення з видачею в магазині за кілька днів |
| `sf-ecom-api.silpo.ua/v1/uk` | 469 магазинів з lat/lon; пошук, фільтр `category`; `price`, `oldPrice`, `displayRatio`, `weighted`; `barcodes` у деталях товару; ціни по `branchId` | EAN лише через окремий запит деталей; магазини з `hasPickup=null` мають порожній каталог |
| `www.atbmarket.com` (HTML) | Пошук `/sch?query=`, каталог, `data-productid`, `product-price__top/bottom`, `data-discount`; ~385 міст (`data-cityid`, у 233 є `data-coord`); магазини міста з координатами й адресами `/shop/shop-store/list-by-city`; вибір магазину сесії `POST /site/setdelivery` (`delivery=0`, `user_store`, `cityid`, CSRF) — так працює самовивіз/доставка на сайті | Немає EAN; HTML може змінитися; ціни прив'язані до сесії (cookie) |
| `api.checkbox.ua/api/v1/receipts/{id}/text` | Текст публічного е-чека Checkbox | Лише чеки ПРРО Checkbox |
| `cabinet.tax.gov.ua/ws/api_public/rro/chkAllWeb` | Чек за QR | **reCAPTCHA** — автоматично недоступно |

Ціни відрізняються по магазинах (виміряно 2026-12-15, пошук «молоко»):

| Товар | АТБ онлайн за замовч. (shop 101332) | АТБ Київ (магазин 1262) | АТБ Дніпро (магазин 53) |
|---|---|---|---|
| 97606 | 71.90 | 69.50 | 68.50 |
| 151913 | 96.50 / 110.30 | 92.90 / 106.50 | 91.90 / 104.90 |
| 152064 | 95.60 | 91.90 | 90.70 |

У Сільпо з ~20 спільних товарів 1–4 мають іншу ціну або перекреслену ціну в іншому магазині (напр. 63.99/71.99 в каталозі за замовчуванням → 58.99/74.49 у Дніпрі, 63.99/74.99 у Львові). Тобто і ціни, і «стара ціна» залежать від магазину, тому історію й антифейк-аналіз треба вести для кожної цінової області: магазину — для мереж з цінами магазину, мережі — для Аврори й EVA з однаковою ціною по мережі (ADR 0002).

Жодне джерело не дає історії цін — її треба накопичувати самим, тому антифейк-оцінка стає повноцінною приблизно через 2 тижні роботи.

Приклад покриття — Київ (наявність мереж у місті підтверджують фікстури зрізу 7e). Точна адреса дому користувача в артефактах не зберігається: вона є лише в налаштуваннях HA, а сценарії специфікацій використовують координати центру міста замість координат дому і записані фікстури переліків.

| Мережа | Магазини в місті | Онлайн-ціни | Рівень магазину | Підтримка |
|---|---|---|---|---|
| АТБ | так | так | ціна + наявність | `atb` |
| Varus | так | так | ціна + акція + залишок | `varus` (власний провайдер) |
| Аврора | так | так | наявність (ціна загальномережева) | `avrora` |
| Сільпо | так | так | ціна + наявність | `silpo` |
| METRO (zakaz.ua) | так | так | ціна + наявність | `metro` |
| EVA | так | так | ціна інтернет-магазину, видача в магазині | `eva` |
| MasterZoo, локальні магазини | так | немає публічного каталогу цін (або не досліджено) | — | ні; покупки звідти враховуються лише через чеки |

Користувач обрав: магазини поруч з домом усіх мереж з публічними онлайн-цінами (zakaz.ua, Сільпо, АТБ, Varus, Аврора, EVA — усі увімкнені за замовчуванням); усі три джерела покупок (список стеження, todo HA, чеки); persistent_notification + наявний Signal notify; формат add-on + інтеграція; місто — з координат HA з пошуком магазинів поруч; AI-клієнт — Claude Duet з власним браузером.

Терміни — у [GLOSSARY.md](../../../GLOSSARY.md); ключові рішення — в [docs/adr/](../../../docs/adr/).

## Goals / Non-Goals

**Goals:**
- Повідомляти лише про реально вигідні ціни на те, що користувач купує, у магазинах поруч.
- Пояснювати кожну оцінку конкретними числами (медіана, мінімум, сусідня мережа), а не «−40%».
- Викривати накручені знижки на товари зі списку стеження.
- Працювати поруч з іншими add-on'ами на x86-сервері HA: помірна RAM, мало запитів; браузерний рушій — лише коли хост показує браузерну перевірку (D22).
- Чиста логіка (нормалізація, зіставлення, аналіз, парсинг чеків і HTML) покрита pytest без мережі.

**Non-Goals:**
- Сканування повних каталогів мереж і «усі знижки міста» — лише товари користувача.
- Вхід в акаунти Сільпо/АТБ («Мої покупки», програми лояльності) і персональні ціни — не в першій версії.
- Розв'язування капч, що вимагають людини (reCAPTCHA, інтерактивні перевірки), зокрема через сторонні сервіси; підробка cookies чи TLS-відбитка в HTTP-клієнті; автоматичне завантаження чеків ДПС (ADR 0003).
- Веб-UI add-on'а (ingress) — налаштування через options flow, перегляд — Lovelace-картка (D19).
- Доставка додому — ні; плата за видачу онлайн-замовлення в магазині (EVA) враховується в плані (D14).
- Обхід категорій каталогу (`category()`) — не потрібен жодному сценарію.
- Англійський переклад інтеграції в першій версії — лише `uk`.

## Decisions

### D1. Add-on = дані й аналіз; інтеграція = все, що стосується HA
Add-on (aiohttp, :8097) робить мережеві запити, пише історію в PostgreSQL (D3), рахує вердикти й формує тексти повідомлень. Інтеграція бере координати (`hass.config`), читає todo, показує сутності, реєструє сервіси, шле повідомлення.
- Чому: важка й крихка частина (скрейпінг, історія, планувальник) живе окремо від event loop HA і оновлюється незалежно; логіка аналізу тестується як чистий Python без HA. Повтор перевіреного патерну `ha-dtek-dnem`.
- Альтернатива: лише інтеграція (HACS) — простіше встановлення, але історія цін і години скрейпінгу всередині HA-процесу, складніше тестувати; користувач явно обрав add-on.
- Альтернатива: add-on сам шле повідомлення через Supervisor API — дублює роботу інтеграції і ламає дедуплікацію/події в одному місці.

### D2. Мінімум залежностей
Add-on: `python3`, `py3-aiohttp`, `py3-asyncpg`, `py3-pillow`, `font-dejavu`, `tzdata` з apk (готові збірки для amd64; `py3-asyncpg` є в Alpine community, наявність у гілці базового образу перевіряється в зрізі 0); `html.parser`, `re`, `statistics` зі стандартної бібліотеки. Без pip-збірок, без браузера в образі (ABKit завантажується лише при браузерній перевірці, D22) і без matplotlib (важкий, з numpy). Pillow потрібен лише для фото, графіків і карток (D17). Інтеграція: `requirements: []`, `dependencies: ["http", "frontend"]`.

### D3. Сховище: PostgreSQL (ADR 0006)
Add-on підключається до зовнішнього сервера PostgreSQL ≥ 17 за опцією `database_url` (напр. add-on PostgreSQL/TimescaleDB у тому ж HA або наявний сервер) через пул `asyncpg` (1–4 з'єднання; connect 5 с, `command_timeout` 15 с, `acquire` 3 с). Усі таблиці — у власній схемі (за замовчуванням `price_radar`; назва — параметр пулу, що задає `search_path`, тому SQL міграцій без префікса схеми, а тести створюють тимчасову схему на тест), тож сервер можна ділити з іншими застосунками. Фото й картки лишаються файлами в `/data` (D17).

Модуль `db.py` — глибокий модуль сховища: його інтерфейс — доменні операції, а не SQL; SQL поза `db.py` заборонений. Операції згруповані за агрегатами: історія (`record_observation(offer, now)` — пише `offers` і `prices` в одній транзакції, `record_availability(store_id, stocks, now)`, `mark_not_found`, `history(product_key, scope_id, days=180, today)` — повертає `(today−days, today]`, сьогоднішній день відкидає `evaluate`), стеження (`watches` з джерелами, ролями й відповідниками, інваріанти «активне/видалене» всередині; `link_products`), каталог (магазини й вибір), покупки (`import_receipt`, `purchases_for(watch)`), документи з TTL (налаштування, паузи хостів, знімки, плани) і `prune(now)`. SQL, пул і міграції — усередині. Адаптер один (PostgreSQL), тому in-memory підробки немає: тести S1 ходять у справжній PostgreSQL (D21).

Типи: ціни — `numeric(10,2)` (у Python — `Decimal`; API серіалізує числом з ≤ 2 знаками через одну функцію), кількості й фасування — `numeric(12,3)`, координати — `double precision`, `score` — `real`, дні — `date` (Europe/Kyiv, рахується в Python з `now`), моменти — `timestamptz`, документи — `jsonb` (кодек реєструється при створенні пулу), переліки — `text` з `CHECK` (простіше мігрувати, ніж `enum`). Поточний час передається параметром; `now()`/`CURRENT_DATE` у SQL не використовуються.

| Таблиця | Поля | Ключі та індекси |
|---|---|---|
| `settings` | key, value `jsonb` (координати, загальний радіус, радіуси мереж `radius_overrides`, мережі, поріг, `city_override`, `quiet_hours` …) | PK key |
| `stores` | chain, store_id, name, address, lat, lon, city, pickup_mode, refreshed_at, gone_at — лише каталог; магазин, що зник із переліку, позначається `gone_at`, а не видаляється | PK (chain, store_id) |
| `store_selection` | chain, store_id, manual, fail_streak, selected_at — один вибраний магазин мережі (єдине джерело ручного вибору; `store_overrides` — лише вхід API); оновлення каталогу його не затирає | PK chain, FK → stores (без каскаду) |
| `products` | product_key (`GENERATED ALWAYS AS (chain \|\| ':' \|\| product_id) STORED`), chain, product_id, title, title_norm, norm_version, brand, ean, size_value, size_unit, unit_kind (generated з size_unit), url, image, category, provider_data `jsonb` (службові поля провайдера, напр. `product_code` Аврори), last_seen — `price_scope` не зберігається: його визначає реєстр мереж; `title_norm` перераховується Python-міграцією, коли `norm_version` застарів | PK product_key; `UNIQUE (chain, product_id)`; індекси (ean), (chain, title_norm) |
| `offers` | product_key, store_id, price, old_price, stock, stock_qty, conditional_offer `jsonb`, seen_at, not_found_since — поточна пропозиція в магазині (наявність, «бачена в останньому скані», зникнення з каталогу) | PK (product_key, store_id); FK → products ON DELETE CASCADE; без FK на stores |
| `prices` | product_key, scope_id (`store_id` або `*`), day, price, old_price, seen_at — лише ціна; наявність в історію не входить | PK (product_key, scope_id, day); індекс (day) для очищення; FK → products ON DELETE CASCADE; без FK на stores |
| `product_links` (`0006_product_links.sql`) | a, b (product_key різних мереж, a < b, `COLLATE "C"`, порядок нормалізує `link_products`), method (`ean\|fuzzy`), score, checked_at — один збіг між мережами на пару, спільний для всіх записів стеження; відхилення — лише `watch_products.role = excluded` конкретного стеження | PK (a, b); індекс (b); `CHECK` різних мереж; FK → products ON DELETE CASCADE |
| `product_match_checks` (`0006_product_links.sql`) | product_key, chain, store_id, ean, checked_at — остання успішна перевірка товару в мережі, навіть якщо збігу немає | PK (product_key, chain); FK → products ON DELETE CASCADE, FK → stores |
| `watches` | id, kind (`product\|need`), title, query_norm, product_key, dismissed, dismissed_in_todo (`true` — видалений пункт ще у todo; `false` — уже зник і нова поява відновить потребу; `null` — ознака не застосовується), created_at, best `jsonb` (пропозиція та її оцінка в контексті цього стеження за останній скан); `CHECK`: `product` ⇒ лише product_key, `need` ⇒ лише query_norm | PK id; `UNIQUE (product_key)`, `UNIQUE (query_norm)` — без умови: видалений рядок лишається, повторне додавання його реактивує (той самий id і сенсор). Активне = `NOT dismissed AND` має джерела; рахує `db.py` |
| `watch_sources` | `watch_id`, source (`manual\|todo\|receipt`), ref (id чека; `''` для `manual` і `todo`), added_at. Для `todo` діє одне джерело на нормалізовану потребу незалежно від кількості однойменних пунктів | PK (`watch_id`, source, ref); FK → `watches` ON DELETE CASCADE |
| `watch_products` | `watch_id`, product_key, role (`self\|match\|candidate\|excluded`), habitual, refreshed_at | PK (`watch_id`, product_key); індекс (product_key); FK → `watches` і products ON DELETE CASCADE |
| `receipts` (`0012_receipts_purchases.sql`) | id (`fiscal:<ФН>:<номер>` або `sha256:<hex>`, D9), fiscal_key (null без фіскального ключа), hash, imported_at, store_text | PK id; `UNIQUE (hash)` і `UNIQUE (fiscal_key)` — дубль за фіскальним ключем **або** хешем; порожні фіскальні ключі не конфліктують |
| `purchases` (`0012_receipts_purchases.sql`) | receipt_id, line_no, day, title, title_norm, title_key (без фасування, для автопотреби), qty, price, total, product_key (null, якщо не розпізнано) | PK (receipt_id, line_no); індекси (day), (title_key, day), (product_key); FK → receipts ON DELETE CASCADE, → products ON DELETE SET NULL |
| `deal_snapshots` (`0005_deal_snapshots.sql`) | deal_id, scan_at, payload `jsonb`, first_seen, last_seen | PK deal_id; індекс (last_seen); очищення 30 днів; знімок і `last_scan` пишуться в одній транзакції; `/api/deals` читає лише знімки останнього завершеного скану |
| `plans` | plan_id, payload `jsonb`, created_at | PK plan_id; TTL 7 днів |
| `host_pauses` | host, until, step | PK host |
| `schema_migrations` | version, applied_at | PK version |

- API віддає `sources` як множину — це агрегат `watch_sources`. Зв'язок покупки зі стеженням рахує Python (`purchases_for`): підтверджений `product_key` або точний збіг назви для товару, а для потреби — збіг `title_norm` за правилами D6. Видалення стеження не губить покупки. Ознака `habitual` для наявних кандидатів враховує актуальні покупки під час читання й скану; сам добір кандидатів переглядається щотижня.
- «Останнє за день» — `INSERT … ON CONFLICT (product_key, scope_id, day) DO UPDATE … WHERE prices.seen_at <= EXCLUDED.seen_at` (старіше спостереження не затирає свіжіше). Зберігання `prices` типово безстрокове; читання й очищення використовують спільне правило зберігання, не вікна оцінки. Очищення `deal_snapshots` (типово 30 днів) і `plans` (типово 7) лишається окремим. Товар із збереженою ціновою історією не видаляється через давність спостереження. Повний ряд передається послідовно, а графік довгого ряду обмежений щільністю пікселів.
- Міграції — послідовні SQL-файли `app/migrations/NNNN_*.sql` (кожен зріз додає свої; таблиця вище — цільовий стан). Кожна: `BEGIN; pg_advisory_xact_lock(hashtext(<схема>))`; повторна перевірка `schema_migrations`; SQL; запис версії; `COMMIT`. Лише вперед, як і в HA. Якщо в БД версія новіша за відому коду (напр. add-on відновлено з бекапу, а БД — ні), add-on не сканує й не пише: `/health` → `database: schema_newer`, інтеграція показує Repairs `addon_outdated`.
- Стан БД у `/health` (завжди HTTP 200): `database: ok|unavailable|migration_failed|schema_newer|version_unsupported` і `schema_version`. Add-on стартує й без БД: процес живий, підключення й міграції повторюються з backoff 5→60 с. Поки стан не `ok`, відповідають лише `/health` і `/api/chains`, решта — 503 `database_unavailable`; скан пропускається, а після відновлення виконується один наздоганяльний скан, якщо плановий пропущено. До першого блокування міграції перевіряємо версію сервера. Якщо вона нижча за 17, не пишемо й негайно показуємо Repairs `database_version_unsupported`. Для `unavailable` лишається `database_unavailable` через 30 хв. Пароль з `database_url` не логується.
- Резервні копії: дані живуть у сервері PostgreSQL і бекапляться разом з ним (для add-on'а PostgreSQL у тому ж HA — бекапом HA; консистентність бекапу працюючої БД перевіряється в 14.2, інакше README радить `pg_dump`); `/data` add-on'а містить лише кеш фото й картки.

### D4. Провайдери за одним контрактом
`Provider` (async), чотири методи — і це весь інтерфейс, через який скан, план та інструменти працюють з мережами:
- `stores(home, city) -> list[Store]`;
- `search(store, query, limit) -> list[Offer]`;
- `fetch_offer(store, product_ref) -> Offer | NotFound` — актуальна ціна й наявність одного товару; стратегію (пакетний `product_v2` у Varus, товар за EAN у zakaz, повторний пошук в АТБ, сторінка товару) обирає провайдер, а не скан;
- `availability(store, offers) -> dict[product_key, Stock]` — для `stock = unknown` (АТБ, Аврора).
Порожній список означає лише «нічого не знайдено». Збій — виняток `ProviderError(kind)` з `kind ∈ {paused(until), blocked, format_changed, unavailable}`; скан і `/health` показують саме цей вид. Offer завжди прив'язаний до магазину (`store_id`) і має `price_scope`. Місто приходить з `geo.py` (вбудований перелік міст України з координатами + `city_override`), тому провайдери не залежать один від одного: АТБ на паузі не ламає Аврору чи EVA.
- АТБ: окремий cookie jar на кожен вибраний магазин у спільному HTTP-клієнті. `GET /` (CSRF + cookie) → `POST /site/setdelivery` (`delivery=0`, `user_store`, `cityid`) → перевірка самовивозу та вибраного магазину у формі пошуку; `data-shopid` карток має бути однаковим і відмінним від `101332` (інтернет-магазин). Сеанс перевстановлюється, якщо перевірка не пройшла або минуло 12 год. Місто АТБ — місто сайту з назвою міста з `geo.py`, інакше найближче з `data-coord`. Перелік магазинів міста дає `POST /site/getstore`, а `list-by-city` — тільки магазини, де наявний конкретний товар. Якщо в радіусі немає магазинів цього міста, мережа йде в `missing`; ручний вибір магазину (`store_overrides`) знімає проблему передмість.
- Сільпо: найближчий магазин з `hasPickup=true`; при порожньому каталозі (0 результатів на контрольний запит) — наступний за відстанню.
- Аврора: ціна загальномережева, тому пошук і ціни робляться без вибору магазину (один запит на всю мережу), а `store_id` Offer — найближчий магазин Аврори в радіусі. Наявність — `popup_get_item_in_shops` за `product_code` (береться з `"sku"` сторінки товару й кешується в `products`) лише для кандидатів у пропозиції та плану, як в АТБ. Ціни в цілих гривнях.
- Varus: власний провайдер замість zakaz.ua (на zakaz.ua Varus є не в усіх містах, а `tms_shop` дає всі магазини міста). Місто — найближче `tms_city` за координатами, магазин — найближчий `tms_shop` цього міста з методом `PICKUP` і `is_darkhub = 0`. Пошук: multisearch → до 40 id → `product_v2` з `_source_include` лише потрібних полів і `sqpp_data_<shop.id>` вибраного магазину (повний документ має ~100 полів `sqpp_data_*`). Публічні `id`/`key` multisearch беруться з конфігурації фронтенду `varus.ua` і перечитуються, якщо multisearch відповідає 401/403.
- EVA: JSON API `api.eva.ua` (не сайт `eva.ua`, який за Cloudflare) із заголовками `Origin`/`Referer: https://eva.ua`. Пошук `search.eva.ua` → id → `products/<id>` для кожного кандидата (пакетного запиту немає, тому деталі тягнуться лише для кандидатів для стеження, ≤20 на запит потреби). `price`/`old_price`: `final_price` і `price`, якщо `final_price < price`. Ціна загальномережева (як в Аврори) — `store_id` = найближчий магазин EVA з `stockists/<ref>`. Ціна «за умови оплати карткою Ощадбанку» й бонуси ігноруються. 403/418 від API → звичайна пауза хоста (D4), жодних обхідних заходів.
- Реєстр мереж: `silpo`, `atb`, `avrora`, `varus`, `eva` і zakaz-мережі (`novus`, `auchan`, `metro`, `ekomarket`, `megamarket`, `tavriav`, …) — одна реалізація `ZakazProvider` з фільтром `retail_chain`; мережа `varus` у zakaz.ua ігнорується, щоб не дублювати. Усі мережі, включно з Авророю та EVA, увімкнені за замовчуванням (порожній `chains` = усі). Нова мережа = новий модуль з чотирма методами контракту і рядок у реєстрі (D20). Парсинг — приватні функції модуля провайдера; тестується через публічний контракт на записаних відповідях (S3), а не окремо.
- Varus `special_price` дійсна лише в межах `special_price_from_date`…`special_price_to_date` (дата Europe/Kyiv). EVA: `fields=id&categories=0` повертає плаский список `results.items`. Лише якщо пошук відповів 401/404, провайдер читає публічний `multisearch.projectId` із конфігурації фронтенду і повторює запит з новим `id`. Обидва запити йдуть через спільний клієнт; браузерний транспорт для EVA не використовується.
- Спільний `HttpClient(transport, clock, pauses)` (`Clock = now() / today() / sleep()`; `pauses` — порт стану пауз з двома адаптерами: PostgreSQL у застосунку й in-memory у тестах S3): на хост 1 одночасний запит, ≥1 с між запитами, User-Agent add-on'а, 2 повтори на 5xx/таймаут, на 403/429 пауза хоста 1→2→4→6 год (стан у `host_pauses`, крок скидається після першого успішного запиту), стан пауз у `/health`. `transport` — шов для тестів: `ReplayTransport` віддає записані відповіді, `clock` — керований час. Для хоста з браузерною перевіркою `HttpClient` перемикається на `BrowserTransport` (D22); провайдери цього не бачать.

### D5. Нормалізація фасування
Пріоритет: структуровані поля провайдера (zakaz `weight`+`unit`, Сільпо `displayRatio`/`weighted`), далі регулярні вирази по назві: мультипак `(\d+)\s*[xх×]\s*(\d+[.,]?\d*)\s*(г|кг|мл|л)`, одиночне `(\d+[.,]?\d*)\s*(г|гр|кг|мл|л|шт)` з межею слова; число перед `%` ігнорується. Базові одиниці g/ml/pcs → `unit_price` за kg/l/pcs.

### D6. Зіставлення
- Між мережами: EAN → нормалізація до GTIN-13 (обрізання провідних нулів zakaz `04820…`, ігнор внутрішніх 14-значних кодів Сільпо, що починаються з `2`). Без EAN (АТБ): бренд (з поля або словника брендів, накопиченого з zakaz/Сільпо) + фасування ±2% + Жаккар токенів ≥ 0.6 (токени: нижній регістр, без пунктуації, без стоп-слів «ТМ», «уп», одиниць).
- Перевірка EAN запитує вибрані магазини за GTIN-13 і підтверджує штрихкод у результаті (за потреби — в деталях Сільпо). Плановий підбір повторюється не частіше ніж раз на 7 днів для того самого штрихкоду й вибраного магазину, навіть якщо збігу не було; помилки провайдера не вважаються перевіркою. Це не обмежує оновлення цін уже відомих відповідників чи явний запит `/api/compare`.
- Потреби: кожне значуще слово запиту має збігатися з початком якогось слова назви; вбудований словник задає основи й винятки (`гречка → греч*`, `молоко → молок*` ≠ `молоч*`, `сир` ≠ `сирок`, `чай` ≠ `чайник`). Відсоток і фасування не надсилаються в пошук: відсоток звіряється з назвою товару, а фасування — з нормалізованою величиною та одиницею за D5. Порівняння `unit_price` лише в межах домінантної одиниці. Відстежуються топ-5 кандидатів за ціною за одиницю в кожній мережі + звичні товари. Хибний відповідник користувач виключає (`reject`) — роль `excluded`.
- Альтернатива: морфологічний аналізатор (pymorphy3 + uk-словник) — точніший, але ~20 МБ залежностей; евристики достатньо для продуктових назв, можна додати пізніше.

### D7. Алгоритм оцінки (чиста функція `evaluate(offer, history, peers, purchase, min_real_discount, today)`; ADR 0007)
1. Вхід аналізу = щоденні фактичні ціни цінової області за 180 днів без `today` (Europe/Kyiv, передається ззовні) у межах збереженої історії. За останні 90 днів рахуються `ref_price` (звична ціна) = медіана, `min_price_90d` і `history_days`; вікна до старту акції відлічуються від її початку.
2. Початок акції = перший день поточної безперервної серії з `old_price`; `pre_promo_min` = мін. ціна за 30 днів до нього — лише довідково (пояснення, графік). Без `old_price` акції немає: `claimed_pct = null`, прапорці фейку не рахуються («падіння ціни»).
3. Прапорці: `inflated_old_price` (90 днів), `price_hike_before_promo`, `always_on_sale` (знаменник `min(60, history_days)`), `overstated_discount`, `lowest_90d`, `short_history`, `cheaper_elsewhere` (відповідник дешевший за одиницю > 1%, а для цілих гривень Аврори ще й > 1 ₴), `cheapest_nearby`. Прапорець з порожнім вікном не ставиться.
4. `fake` = `overstated_discount` ∧ `real_pct < 15` ∧ (`inflated_old_price` ∨ `price_hike_before_promo` ∨ `always_on_sale`) — межа 15% фіксована й не залежить від `min_real_discount`, тож зміна порога не перетворює фейк на не-фейк і навпаки. Решта — за `min_real_discount`; при `history_days < 14` — порівняння з медіаною peers і позначка «мало історії».
5. Вердикт рахується для кожної пропозиції з `watch_products` (крім `excluded`). Найкраща пропозиція для стеження = найкращий вердикт → `unit_price` → ціна серед тих, що не `out_of_stock` і бачені в останньому скані. Вигідні пропозиції для стеження: найкраща загалом + найкраща серед звичних товарів, якщо інша.
6. `score` = min(1, clamp(real_pct/50) × (1.0 / 0.8 для `good` без `lowest_90d`) × (1.2 якщо регулярна покупка)) — лише для сортування. Для `good` за короткої історії замість `real_pct` у `score` береться відсоток від медіани відповідників, але саме поле `real_pct` лишається знижкою від власної історії.
7. `reasons`, `message` і `message_parts` (`{text, style: plain|bold|link, href?}`) формуються в add-on'і (українською, ₴ з 2 знаками); інтеграція лише рендерить `message_parts` у markdown / стилізований / простий текст з екрануванням `* ~ [ | \``.
- Чому медіана, а не середнє: стійка до коротких акцій і разових стрибків; «вічна акція» автоматично стає звичною ціною.
- Чому `pre_promo_min` лише довідково: правило Omnibus адресоване магазинам і рахується від їхньої ціни, а наші дані — щоденні спостереження з пропусками; вердикт стоїть на власній медіані, а мінімум до акції лише пояснює картинку.

### D8. Цикл сканування
`scheduler`: після `POST /api/settings` і далі у фіксовані години `scan_times` (за замовч. 08:00 і 18:00 Europe/Kyiv): оновити перелік магазинів (якщо старше 24 год; стабільний вибір — магазин міняється лише після 3 невдалих сканів поспіль, зникнення з переліку чи зміни налаштувань) → для кожного активного стеження оновити відповідники/кандидатів (якщо старше 7 днів) → `fetch_offer` для всіх `watch_products` у кожній з вибраних мереж (один метод для всіх 6 провайдерів) → `record_observation(offer, now)` → перерахувати оцінки → крок наявності: `availability()` для кандидатів у вигідні пропозиції зі `stock = unknown` → записати знімок у `deal_snapshots` + `settings.last_scan`. Один скан за раз (`asyncio.Lock`). Орієнтовний обсяг: 30 записів стеження × (топ-5 + звичні) × 6 мереж ≈ 300–500 запитів ≈ 5–8 хв на скан із лімітом 1 rps/хост (хости паралельні).

Для потреб скан повторює підбір до завершення семиденного інтервалу після відновлення стеження або зміни набору вибраних магазинів. Пошук, розпочатий до такої зміни, не скасовує наступний підбір.
- Чому фіксовані години, а не інтервал: ранковий скан встигає до походу в магазин, вечірній ловить денні зміни; повідомлення в тихі години (22:00–08:00) інтеграція відкладає.
- Каталоги, залежні від місця, оновлюються також при зміні міста або координат; загальні каталоги зберігають кеш 24 год. Якщо змінити місто в налаштуваннях HA, мережі повертаються до автоматичного вибору магазину (Q16).

### D9. Чеки

`POST /api/receipts` приймає рівно одне з полів `text` або `url` і повертає `200` з `id`, `duplicate`, `items` та `unparsed`. Підтримується публічне посилання `https://check.checkbox.ua/{uuid}`. Дата безпосередньо з чека має перевагу; якщо її немає, використовується дата імпорту за Києвом (Q20). Для автоматичної потреби потрібні два різні чеки за 90 днів з однаковою назвою після вилучення фасування й відсотка жирності. Статистика стеження рахує позиції, середню ціну за одиницю й середній інтервал між різними датами покупки.

Парсер рядків: позиція = рядок назви + рядок `кількість x ціна = сума` або одиночний рядок `назва … сума [літера ПДВ]`; стоп-слова службових рядків (СУМА, ПДВ, КАРТКА, ГОТІВКА, РЕШТА, ЧЕК, ФН, ЗН, ПН…). Ідентифікатор чека — `ФН`+номер чека, якщо знайдені, інакше SHA-256 нормалізованого тексту. Checkbox: з URL береться UUID → `GET api.checkbox.ua/api/v1/receipts/{uuid}/text`. ДПС не підтримується через reCAPTCHA (обхід суперечить принципам, як і в `ha-dtek-dnem`).

### D10. Повідомлення — в інтеграції
Дедуплікація за `deal.id` (`<product_key>@<scope_id>@<ціна>`) в `homeassistant.helpers.storage.Store`: `id → last_seen`; повтор, якщо пропозиція була відсутня ≥ 7 днів; записи старші 30 днів видаляються. Тихі години (`quiet_hours`, 22:00–08:00) — нові пропозиції накопичуються до першого циклу після них. Одне зведене повідомлення за цикл; Signal отримує лише вигідні пропозиції. Ціль — `notify_target`: у користувача це notify-сутність `notify.rozumnii_dim` (група Signal «Розумний дім», інтеграція [ha-signal-wsrpc](https://github.com/07artem132/ha-signal-wsrpc)), куди вже шле `ha-dtek-dnem` через `notify.send_message`; тому сутності отримують `notify.send_message` з `entity_id`, а legacy-сервіси (`notify.signal` від `signal_messenger`) — прямий виклик. `notify.send_message` приймає лише `message`/`title`, тож для фото й жирного шрифту потрібен власний сервіс `signal_wsrpc.send_message` з новими полями (D18), а до їх появи — простий текст із посиланнями; фейки — лише в persistent у розділі «Не ведіться». Подія `price_radar_deal` для власних автоматизацій (напр. додати товар у todo).

### D11. Конвенції репозиторію
Репозиторій — `https://github.com/07artem132/ha-price-radar` (`url` у `config.yaml`, `documentation`/`issue_tracker` у `manifest.json`, `repository.yaml`). Структура орієнтовна — фіксуються межі модулів, а не імена файлів:
```
repository.yaml
README.md
.github/workflows/ci.yml          # pytest (сервіс postgres 17 і 18) + compileall
price_radar/                      # add-on
  config.yaml  Dockerfile (+ tzdata)  run.sh  translations/uk.yaml
  app/  server.py db.py models.py http.py clock.py geo.py normalize.py matching.py
        analysis.py receipts.py scheduler.py messages.py planning.py
        media.py render.py  data/ua_cities.json  data/stems.json  migrations/NNNN_*.sql
        providers/ base.py zakaz.py silpo.py atb.py avrora.py varus.py eva.py
  integration/price_radar/        # копіюється в /config/custom_components
    __init__.py manifest.json const.py client.py coordinator.py config_flow.py
    entity.py sensor.py repairs.py notify_send.py media_view.py llm.py
    services.yaml strings.json translations/uk.json
    frontend/price-radar-card.js
tests/  fixtures/{api,providers,receipts}/  addon/  integration/
```
`client.py` — `AddonClient`, єдиний порт інтеграції до add-on'а (HTTP-реалізація + `FakeAddonClient` у тестах); `llm.py` — LLM API для MCP (D15). Коментарі й тексти — українською; версія add-on'а = версія інтеграції в `manifest.json`.

### D12. HTTP API add-on'а (контракт для інтеграції)
Ендпоінти: `/health` (з `api_version`, станом провайдерів і пауз), `/api/settings`, `/api/stores` (`?chain=&all=true` — усі магазини мережі для ручного вибору), `/api/chains`, `/api/search`, `/api/compare`, `/api/availability` (POST), `/api/watchlist` (GET/POST/DELETE, `/{id}/reject`), `/api/shopping`, `/api/receipts`, `/api/deals`, `/api/scan`, `/api/history?product_key=&store_id=&days=`, `/api/plan` (POST), `/api/plan/{plan_id}` (GET), `/api/image/{product_key}`, `/api/chart/{product_key}.png`, `/api/deals/{deal_id}/card.png`; помилки `{"error": "..."}` з HTTP 4xx/5xx.

Для точного порівняння `GET /api/compare` приймає `product_key` відомого товару або `q` (GTIN чи назву). Для назви перший доступний результат пошуку у вибраних магазинах задає товар; для неоднозначної назви клієнт може уточнити `product_key` після `/api/search`. Відповідь `{offers, errors}` містить пропозиції з оцінкою, відсортовані за ціною за одиницю; `errors` містить лише мережі, що не відповіли успішно.

`POST /api/availability` приймає `{"product_keys": ["мережа:артикул"]}` для відомих товарів, зокрема з пошуку або порівняння. Повертає `{items, errors}`: у `items` — `product_key`, `chain`, `store_id`, `stock` і `stock_qty` для вибраних магазинів; дублікати пропускаються. Якщо магазин не вибрано, товар пропускається; помилка мережі йде в `errors` та `/health` і не заважає іншим мережам. Дані товару перевіряються у провайдера; якщо він не повідомив залишку, використовується окремий запит наявності з кешем провайдера. Перевірка не записує ціни до історії. Некоректне тіло повертає `400`, невідомий ключ — `404`.

Для ручної потреби `POST /api/watchlist` приймає `{"kind": "need", "query": "гречка"}`. `GET /api/watchlist` повертає `candidates` для `need` або підтверджені `matches` для `product`: стислий список `product_key` і `title` без виключених позицій. `POST /api/watchlist/{id}/reject` приймає `{"product_key": "мережа:артикул"}` і повертає `204` для кандидата або відповідника цього стеження (включно з повторним виключенням), `404` — якщо підстави для виключення не знайдено.

`POST /api/scan` запускає скан у фоні; `GET /api/scan` повертає `running` і збережений `last_scan`. Для `POST /api/settings` і `POST /api/watchlist` інтеграція передає `?scan=true`: зміни налаштувань або нове стеження запускають скан, а під час активного скану зміни об’єднуються в один наступний скан. `scan_pending` у відповіді вказує, що інтеграція має дочекатися завершення скану перед оновленням даних.

`POST /api/shopping` приймає повний знімок `{"items": [{"summary": "Молоко 2 шт", "description": null}]}` та повертає `204`. `description` необов’язковий; `items: []` означає, що невиконаних пунктів немає. Некоректний знімок повертає `400` і не змінює джерела.

`POST /api/plan` приймає `{"items": [{"query": "гречка", "amount": 2, "unit": "kg"}], "criteria": {"mode": "cheapest", "max_stores": 2}}`. У кожній позиції замість `query` можна передати `product_key`; `unit` і весь блок `criteria` необов’язкові. `packs` — потрібна кількість упаковок (для вагового товару — кг), `quantity` — кількість, яку можна придбати, а `sum` — її вартість. `requested` містить `amount` і `unit`. Плата за видачу входить до `sum` магазину і `total`; штраф за додатковий магазин впливає лише на вибір, не на суму до сплати. `GET /api/plan/{plan_id}` повертає той самий збережений план упродовж семи днів, без звернень до магазинів.

| Тип | Поля (основні) | Де |
|---|---|---|
| Store | chain, store_id, name, address, distance_km, manual, pickup_mode (`shelf`/`online_pickup`) | `/api/stores` |
| Offer | product_key, chain, store_id, price_scope, pickup_mode, title, brand, price, old_price, size_value/unit, unit_price/unit, ean, url, image, stock, stock_qty, conditional_offer, seen_at, last_seen | `/api/search`, `/api/compare` |
| Evaluation | verdict, flags[], reasons[], score, ref_price, min_price_90d, pre_promo_min, real_pct, claimed_pct, history_days | вкладено в `Offer` або `Deal` |
| `Deal` | id, offer, evaluation, `watch_id`, habitual, message, message_parts[], purchase | `/api/deals` |
| `Watch` | id, kind, title, product_key, sources[], candidates[] або matches[], best (Offer+Evaluation), best_habitual, purchase | `/api/watchlist` |
| History | product_key, scope_id, price_scope, points[{day, price, old_price}], ref_price, min_price_90d, pre_promo_min | `/api/history` |
| Plan | plan_id, stores[{store, items[{product_key, title, url, packs, quantity, requested, available_qty, price, sum, stock, verdict, savings, notes}], fee, sum}], total, savings, partial[], unavailable[], stale[] | `/api/plan` |

`api_version` зростає при несумісній зміні; інтеграція перевіряє його в `/health` і створює Repairs (`ha-integration`). Приклади відповідей — спільні golden-фікстури `tests/fixtures/api/` для тестів add-on'а і `FakeAddonClient` інтеграції. Порт 8097 (8099 зайнятий add-on'ом ДТЕК). Без авторизації: порт доступний лише в мережі Supervisor, як у `ha-dtek-dnem` (ADR 0008).

### D13. Наявність по магазинах
Перевірено 2026-12-15: zakaz.ua дає `in_stock`, `verbose_stock` (`running_out`), `available_for_cart`; Сільпо — числове `stock` у магазині; АТБ — `GET /shop/shop-store/list-by-city?product_code=&city_id=` повертає тільки магазини з товаром (97606 у Києві: 160 з 166; неіснуючий код → 404). `/shop/catalog/productavailable` АТБ відповідає 403, тому не використовується. Перевірено 2026-12-15: Varus — `qty` і `in_stock` у `sqpp_data_<shop.id>`; Аврора — HTML `popup_get_item_in_shops` з блоками «№<магазин> <адреса> … В наявності | Закінчується» (для зразкового товару — частина магазинів міста; магазину немає в переліку → `out_of_stock`). Наявність — окреме поле `stock`, не впливає на історію й вердикт, лише на план і рекомендації: повідомляти про вигідну ціну на товар, якого немає в магазині, — шум, тому `deal-notifications` пропускають `out_of_stock` (АТБ-запит наявності робиться лише для кандидатів у вигідні пропозиції та для плану, щоб не множити запити).

### D14. План закупівлі (`POST /api/plan`)
- Два кроки: `prepare_plan_inputs(items, criteria, budget=20 s)` — оновлює Offer старші 24 год, запитує `availability()` для `stock = unknown`, бере вартість видачі EVA з `shipping-info`; що не встигло — у `stale` з часом оновлення. Далі чиста функція `plan(PlanInputs, criteria)`, де `PlanInputs` = Offer + вердикти + звичні ціни + вартість видачі + `now`.
- Позиція: `amount` + `unit` (`pack|kg|l`); результат — `requested`, `packs`, `available_qty`. Кандидат покриває позицію, якщо `stock_qty ≥ packs` або залишок невідомий; інакше позиція в `partial`. Покриття > `max_overbuy_ratio` (1.5) × запитаного не обирається, якщо є альтернатива; інакше примітка «купуєте 9 л замість 3 л».
- Вартість кандидата = `ceil(amount / size) × price` (вагові: `amount_kg × price`). `cheapest` — мінімальна вартість, тай-брейк ціна за одиницю. `deals_first` — найкращий вердикт (`great`, потім `good`), чия вартість ≤ мінімальна × (1 + `deals_premium_pct`, 15%), інакше як `cheapest`. `fake` завжди оцінюється лише за фактичною ціною.
- Вибір комбінації магазинів — лексикографічно: повне покриття, часткове покриття, менше позицій з надлишком, більше допустимих `great` та `good` (лише `deals_first`), найменша ефективна вартість, ціна за одиницю при рівності вартості позиції, сумарна відстань, id магазинів. Допустиму націнку рахують від найнижчої ціни для тієї ж повноти й групи надлишку серед магазинів, що відповідають критеріям.
- Ефективна вартість = сума позицій + плата за видачу + `store_penalty_uah` (30 ₴) × (k−1). Штраф не входить до `total`. Поріг безкоштовної видачі EVA перевіряється за сумою вибраних позицій, без підміни товарів для досягнення порога. Якщо умови EVA різняться, беруть найбільшу плату й найсуворіший поріг; позицію без відомих умов не включають. Магазинів поруч не більше за кількість мереж, тож перебираються всі комбінації до `max_stores`.
- Для активних стежень використовуються активні зв’язки `watch_products`: роль `excluded` ніколи не належить до вхідних кандидатів плану.
- Разові позиції (поза списком стеження): пошук без запису в історію, `savings = null`, підказка «додати у стеження».
- Критерії користувача за замовчуванням: «найдешевше за кг або дуже великі знижки» = `cheapest` + підказка «про запас» для `great`; асистент може попросити `deals_first`.

### D15. AI-асистент через вбудований MCP Server HA, а не власний MCP-сервер
- Інтеграція реєструє `llm.API` (`price_radar-<entry_id>`) з інструментами з `assistant-tools`; інтеграція HA «Model Context Protocol» сама віддає його на `/api/mcp/price_radar-<entry_id>` (Streamable HTTP, OAuth HA). Мінімальна версія HA — 2026.10: вона має анотації та результати інструментів, але ще не має поля `requires_admin`. Тому API перевіряє адміністратора за контекстом HA перед видачею інструментів.
- Чому не MCP в add-on'і: не потрібні власна авторизація, TLS і відкритий порт назовні; клієнт (Claude) підключається тим самим URL HA, що й для решти будинку; інструменти доступні й локальному Assist.
- Інструменти — тонкі обгортки над HTTP API add-on'а; бізнес-логіка лишається в add-on'і (D1). Змінювальні інструменти мають `read_only=False`, тож клієнт питає дозвіл перед викликом.
- Для вибору товару асистент починає з публічної вибірки `catalog_query` у режимі `recommendations`. Пошук не стає стеженням. HA показує ціни за 100 г або 100 мл лише за відповідної одиниці, строк і джерело спостереження. Перевага за рейтингом не доводить якість, склад або придатність для мети. Свіжий пошук і порівняння передають доступні публічні оцінки з кількістю голосів окремо від знижки.
- Окреме доручення перевірити незалежний рейтинг дозволяє `compare_prices(product_key, review_source=listex)` для одного товару, не всього списку. Add-on звіряє GTIN, варіант і магазин до й після перевірки через той самий клієнт, що й панель. Оцінка окрема від магазину, без текстів, авторів, підміни ціни і запису в історію. Профіль і чеки не передаються. Умова оплати й підтвердження змін не послаблюється.
- Назви інструментів без префікса домену, бо це власний API, а не внесок у `assist`.

### D16. Кошик в акаунті мережі — руками Claude Duet у його браузері, а не через API в add-on'і
Клієнт користувача — **Claude Duet** (проактивний агент Anthropic, вийшов із research preview 10.12.2026; доступний в Україні, крім окупованих регіонів). За [довідкою](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet) він: використовує конектори акаунта Claude (сюди підключається MCP Server HA як custom connector); має власний хмарний браузер для сайтів без конектора; вхід із паролем/SMS користувач проходить сам через захищену форму або взявши керування браузером, а cookies і кошики лишаються в браузері Duet; на перевірці «людина чи ні» Duet просить користувача продовжити; питає підтвердження перед оплатами й важливими діями; вміє рутини за розкладом.

Тому кошик в акаунті не потребує, щоб add-on знав API кошика чи зберігав токени: Price Radar дає план (що, де, скільки, посилання на товари), а Duet у своєму браузері відкриває сайт мережі, обирає самовивіз з указаного магазину й кладе товари в кошик. Оформлення й оплату підтверджує користувач.

Факти, на яких це стоїть (перевірено 2026-12-15), і чому варіант «кошик через API add-on'а» відкинуто:
- **АТБ**: кошик працює в межах cookie-сесії сайту: `POST /shop/cart/wquantity` JSON `{quantity, shopid, productid, searchadd, measure}` + CSRF додає товар з ціною вибраного магазину (перевірено анонімно: `{"res":true,"price":"69.50",...}`). Анонімний кошик обмежений («для більшої кількості авторизуйтесь»). Вхід — за номером телефону й SMS-кодом; ендпоінт входу у статичному JS не знайдено (модальне вікно вантажиться окремо). Невідомо, чи кошик залогіненої сесії синхронізується із застосунком.
- **Сільпо**: сайт `silpo.ua` віддає Cloudflare-перевірку («Just a moment...»), API кошика в `sf-ecom-api` не знайдено (`/v1/uk/basket*` → 404 «No route configured»). Без обходу Cloudflare (суперечить принципам) API кошика не з'ясувати.
- **zakaz.ua**: не досліджено.
- Отже, власний кошик через API в add-on'і вимагав би зворотної розробки входу, зберігання токена сесії й ламався б від будь-якої зміни сайту; браузер Duet проходить той самий шлях, що й людина, а Cloudflare-перевірку Сільпо — разом з користувачем (без обходу).

Наслідки для цієї зміни: кожна позиція плану містить `url` сторінки товару на сайті мережі, а магазин — мережу, назву, адресу й підказку, як обрати його на сайті (АТБ: місто + адреса для «Самовивіз»; Сільпо: адреса магазину; zakaz.ua: сайт мережі на `*.zakaz.ua` + адреса; Varus: місто + магазин для самовивозу; Аврора: місто + номер і адреса магазину для «Самовивіз з магазину», «замов до 14:00 — забирай сьогодні»; EVA: `«Точки видачі EVA.UA»` + номер і адреса магазину, доставка в магазин займає дні, 69 ₴ до 499 ₴ суми). `api_prompt` пояснює Duet порядок дій і заборону підтверджувати замовлення чи оплату без користувача. `create_pickup_list` лишається для тих, хто збирає кошик сам.

### D17. Фото, графіки й картки рендерить add-on
Перевірено 2026-12-15: фото відкрито віддають усі три мережі — zakaz.ua (`img.s150x150…s1350x1350`, `web_url`), Сільпо (`https://images.silpo.ua/products/300x300/<icon>` → 200 image/png; `/webp/` теж є), АТБ (`src.zakaz.atbmarket.com/cache/photos/…jpg` → 200 image/jpeg; посилання `/product/<slug>`); 2026-12-15 — Аврора (`images.avrora.ua/images/thumbnails/250/250/detailed/…jpg`, посилання — `href` картки) і Varus (`https://varus.ua/img/product/294/294/<sku>?t=<fv_image_timestamp>` → 200 image/webp; посилання `https://varus.ua/<url_path>` → 200). WebP Pillow декодує, кеш фото однаково зберігає JPEG. EVA: `picture` з пошуку (`pwa-api.eva.ua/img/300/300/resize/<image>`) або `cdn-prod.eva.ua/img/0/0/source<image>`, посилання `https://eva.ua/ua/pr<id>/`.
- Рендер у add-on'і (Pillow + DejaVu): одна PNG-картка пропозиції однаково виглядає в persistent, Signal, картці дашборда й у Duet; логіка — чиста функція з тестами. Альтернатива SVG дешевша, але Signal не показує SVG як картинку.
- Браузер не додає токен HA до `<img>`, а add-on доступний лише в LAN, тому медіа віддаються через view інтеграції з підписаними шляхами (`async_sign_path`): 30 днів у persistent, 5 хв у картці дашборда, 24 год для асистента. Фото мереж у картці й `entity_picture` беруться напряму з CDN мереж.
- Картки повідомлених пропозицій зберігаються 30 днів (`/data/cards/<sha1(deal_id)>.png`), дані для перемальовування — у `deal_snapshots`, щоб старі повідомлення не показували биту картинку навіть після перезапуску.

### D18. Фото й жирний шрифт у Signal: зміни у двох репозиторіях користувача + повернення до тексту
Перевірено 2026-12-15 у вихідному коді:
- `SignalCliNet.WsRpcServer` (add-on прив'язаний до v2.3.4) по RPC віддає лише `sendTextMessage {account, recipients[], message, messageId?, textStyle?}`; `textStyle` — масив `start:length:STYLE` у UTF-16 (з v2.6.0). Бібліотека має `SendAttachmentMessageAsync` з `base64Attachments {filename: base64}` (обмеження: 1 група або 10 контактів за раз), але RPC-методу немає.
- `ha-signal-wsrpc`: служба `signal_wsrpc.send_message {config_entry_id?, recipients[], message}` і notify-сутності з фіксованим одержувачем; клієнт викликає лише `sendTextMessage`.

Контракт для окремих змін у тих репозиторіях (Price Radar від них не залежить для роботи):
- **WsRpcServer** — новий RPC `sendAttachmentMessage {account, recipients[], message, attachments: [{filename, contentType, base64}], messageId?, textStyle?}` через той самий авторизаційний шлюз, бюджет, ідемпотентність і alias-адресатів, що й `sendTextMessage`; ліміти — до 10 вкладень, до 8 МБ кожне, до 25 МБ разом, інакше JSON-RPC `-32602`; тіла й вкладення не логуються.
- **ha-signal-wsrpc** — служба `signal_wsrpc.send_message` отримує: `entity_id` (notify-сутність цієї інтеграції, альтернатива `recipients`, рівно одне з двох), `text_mode: normal|styled` (`**жирний**`, `*курсив*`, `~закреслений~` → діапазони `textStyle` в UTF-16, маркери прибираються; як `text_mode` у `signal_messenger`), `attachments: [{filename, content_type, data(base64)}]` → `sendAttachmentMessage`, `message_id` → `messageId`. Сервер без методу (`-32601`) → `HomeAssistantError` «Сервер Signal не підтримує вкладення — оновіть add-on Signal WsRpcServer». Add-on `signal_wsrpc_server` оновлює `SERVER_VERSION` до релізу з новим методом.
- Відмова сервера без методу — `HomeAssistantError(translation_domain="signal_wsrpc", translation_key="attachments_unsupported")`: структурований маркер, а не текст.
- Price Radar визначає підтримку не за версією, а за першою спробою: відмова за типом винятку (`vol.Invalid`/`ServiceValidationError`, `ServiceNotFound`, `translation_key = attachments_unsupported`) → простий текст до перезапуску HA (`deal-notifications`). Так немає жорсткої залежності від порядку релізів. Самі зміни WsRpcServer і ha-signal-wsrpc — окремі OpenSpec-зміни в тих репозиторіях; тут лише контракт і повернення до тексту.

### D19. Власна Lovelace-картка
Звичайні сутності не показують фото, перекреслену ціну й вердикт разом. Картка — один файл ванільного JS (custom element із shadow DOM, без Lit і збірки, бо HA не гарантує доступ до свого Lit, а збірка ускладнює CI), читає атрибути сенсорів, підключається автоматично через `frontend.add_extra_js_url` і має візуальний редактор через `getConfigForm`. CI перевіряє синтаксис `node --check`.

### D20. Мережі поруч: лише ті, що мають публічні онлайн-ціни
- Магазин поруч потрапляє в моніторинг, лише якщо його мережа має провайдер у реєстрі (D4). Перелік магазинів кожна мережа дає сама, з координатами (zakaz `address.coords`, Сільпо `latitude/longitude`, АТБ `site/getstore`, Аврора `rescarriers.get_stores`, Varus `tms_shop`, EVA `stockists/<ref>`), тому OSM/Overpass не потрібен у рантаймі; його використано лише для дослідження покриття.
- Мережі без публічного каталогу цін (локальні магазини) не скануються; покупки там враховуються через імпорт чеків (частота покупок і звички), але ціни з чеків не стають «ціною магазину» для порівняння. Джерело, яке віддає дані лише після перевірки WAF/Cloudflare, не використовується (без обходу захисту, Non-Goals): EVA підключено лише тому, що її JSON API відповідає без перевірок; якщо API почне вимагати перевірку, провайдер `eva` переходить у паузу й `/health` це показує.
- EVA продає онлайн з видачею в магазині: план (pickup-planning) додає вартість видачі за даними `shipping-info` до суми магазину й позначає, що товар буде не сьогодні. Ціна EVA — інтернет-магазину; чи збігається вона з цінником на полиці магазину, не перевірено, тому план бере саме видачу онлайн-замовлення.
- Аврора — мультимаркет із великою часткою побутових товарів: одиниці «шт», «мл», «г» і зіставлення за назвою (EAN немає) працюють так само, як для АТБ; загальномережева ціна означає, що порівняння між магазинами Аврори не має сенсу, а порівняння з іншими мережами — має.
- Альтернатива: «будь-який магазин з OSM» з ручним введенням цін — відкинуто: ручні ціни не дають історії й суперечать меті «без ручної роботи».

### D21. Testing Decisions
Тестуємо поведінку через публічні шви, а не внутрішні функції. CI — `pytest` + `compileall` (+ `node --check` для картки з появою картки).
- **S1 — HTTP API add-on'а**: `aiohttp` test client над справжнім застосунком з провайдерами на `ReplayTransport`, справжнім PostgreSQL (у CI — сервіс-контейнер, локально — `PRICE_RADAR_TEST_DSN`; кожен тест у власній тимчасовій схемі з міграціями) і керованим `Clock`. Тут перевіряються сценарії, що за своєю суттю про стан і HTTP: сховище, історія, стеження, знімки, імпорт чеків, наявність, плюс по одному наскрізному сценарію для областей S4: запит → відповідь.
- **S2 — інтеграція**: `pytest-homeassistant-custom-component`, фікстура `hass` і `FakeAddonClient` на golden-фікстурах `tests/fixtures/api/` (тих самих, що перевіряє S1). Перевіряються сенсори, повідомлення (persistent, notify, Signal-повернення), media view, options flow, LLM-інструменти. Типи винятків HA беруться з реального пакета HA, а не підробляються.
- **S3 — контракт провайдера**: один набір контрактних тестів, що проганяється для кожного з 6 провайдерів на записаних відповідях (`tests/fixtures/providers/<chain>/`): `stores`, `search`, `fetch_offer`, `availability`, види `ProviderError`.
- **S4 — чисті функції**: `evaluate`, `plan(PlanInputs)`, `normalize`, парсер чеків, `messages`, `next_run(now, scan_times)` — табличні тести, де рядок таблиці = сценарій специфікації (історія — список спостережень, `PlanInputs` — літерал). Сюди йде більшість сценаріїв `discount-analysis`, `pickup-planning`, нормалізації й чеків. S1 для цих областей тримає по одному наскрізному сценарію (2 скани → `/api/history` → вердикт; `/api/plan` на одній фікстурі). Рендер перевіряється за структурою PNG, а не пікселями.
- **Що таке добрий тест**: перевіряє лише зовнішню поведінку через один із чотирьох швів, читається як сценарій специфікації, не ходить у БД побічним каналом і не підробляє власні модулі; підробки лише на межі системи (`ReplayTransport`, `FakeAddonClient`, керований `Clock`). Записані відповіді оновлює `tools/record_fixtures.py`; їх свіжість перевіряється вручну раз на квартал. Попередній досвід — тести `ha-dtek-dnem`.
- CI: `postgres:17` (мінімум) і `postgres:18` (основна), окремий `postgres:16` лише для перевірки відмови; при `CI=true` без `PRICE_RADAR_TEST_DSN` тести БД падають, а не пропускаються.
- Час: `record_observation(offer, now)`, `evaluate(..., today)`, `plan(PlanInputs(now))` — жодного `datetime.now()` у логіці; день — Europe/Kyiv (`tzdata` в образі).

### D22. Браузерний транспорт ABKit (ADR 0003)
- Ознака перевірки: відповідь 403/503 із заголовком `cf-mitigated: challenge` або сторінкою «Just a moment…» (інші WAF — за тим самим інтерфейсом `is_challenge(response)` у `HttpClient`). Звичайні 403/429 без перевірки — пауза, як раніше.
- Тоді хост позначається `transport = browser` на 24 год (`host_pauses.browser_until`, переживає перезапуск), після чого знову пробується звичайний HTTP; той самий запит одразу повторюється через рушій.
- `BrowserTransport` керує одним процесом `ABHost` через його протокол (кадри: 4-байтова довжина LE + JSON у stdin/stdout; `hello` → `open` → `events` → `eval` → `close`). Процес стартує ліниво при першому запиті через рушій і завершується після 2 хв без запитів (тобто після скану) або при зупинці add-on'а; профіль — `ABHost --data-dir /data/abkit-profile`, тож cookies, отримані після перевірки, живуть між сканами, як у браузері користувача.
- Запит: один блок на origin запиту (напр. `https://api.eva.ua/`) відкриває його корінь і чекає події `loaded`; далі сам запит виконується через `eval` у світі `isolated`: `fetch(url, {credentials: "include"})` того самого origin → `{status, headers, body}` (так само для JSON і HTML). Поки відповідь — сторінка перевірки, клієнт чекає наступного `loaded` (сторінка перевірки сама ставить cookie й перезавантажується) і повторює; загалом до 30 с. Жодних скриптів у світі сторінки, `identity` і підробки ознак — сторінка бачить звичайне вікно.
- Перевірка не зникла за 30 с, або на сторінці капча, що вимагає людини (reCAPTCHA, інтерактивний Turnstile) → `ProviderError(blocked)` і пауза хоста за звичайними правилами; капчі не розв'язуються.
- Ті самі ліміти: 1 одночасний запит і ≥ 1 с між запитами на хост, ті самі паузи.
- Рушій: закріплена версія ABKit (`linux-musl-x86_64` — образ add-on'а на Alpine, `amd64`) із SHA-256 у коді; збірка обирається за `platform.machine()` з таблиці «архітектура → назва збірки, SHA-256», щоб follow-up `aarch64` додав лише рядок. Завантажується з `build.stencil.so` у `/data/abkit/<version>` при першій перевірці, а не в образ (≈160 МБ архіву); невдале завантаження → `blocked` з причиною в `/health` (`download_failed`, `sha256_mismatch`, `extract_failed`, `unsupported_architecture`), повторна спроба — після перезапуску add-on'а. Опція `browser_fallback` (за замовчуванням `true`) вимикає транспорт повністю.
- `/health` показує в `hosts` хости з `transport: "browser"` і `until` (решта ходять звичайним HTTP) і в `browser` стан рушія (`absent|downloading|ready|failed`, `disabled` при `browser_fallback: false`) з `reason` для `failed`.
- Тести: S3-контракт `BrowserTransport` проти локального `aiohttp`-сервера, що імітує перевірку (без cookie — 403 `cf-mitigated: challenge` і сторінка, що JS-ом ставить cookie й перезавантажується; з cookie — JSON). Справжній `ABHost` (`linux-x86_64` у WSL/CI, кешується); такі тести мають маркер `browser`, у CI вони обов'язкові.

## Risks / Trade-offs

- [EVA закриє JSON API тим самим Cloudflare, що й сайт] → `HttpClient` перемикає хост на браузерний транспорт ABKit (D22); якщо перевірка вимагає людини — пауза хоста, решта мереж працює; `/health` і README пояснюють причину.
- [ABKit: ≈160 МБ завантаження, браузерний процес на час скану, сотні МБ RAM `[INFERENCE]`] → рушій завантажується лише при першій перевірці, процес живе лише під час скану, `browser_fallback: false` вимикає транспорт; вимір RAM і часу на сервері HA в 14.2.
- [ABKit — молодий проєкт, протокол може змінитися] → версія й SHA-256 закріплені в коді; клієнт перевіряє `revision` з `welcome`; оновлення версії — окремий PR з прогоном S3 `browser`.
- [Залежність від окремого сервера PostgreSQL] → `database_url` з перевіркою при старті, `database: unavailable` у `/health`, Repairs `database_unavailable`; скан пропускається, а не падає; README описує встановлення add-on'а PostgreSQL. Сервер PostgreSQL додає ~30–60 МБ RAM `[INFERENCE]`.
- [Неофіційні API змінюються без попередження] → парсинг ізольований у модулі провайдера з фікстурами; збій одного провайдера не зупиняє інших; `/health` показує помилки провайдерів; README пояснює, де правити.
- [АТБ блокує/змінює HTML] → рідкі запити, пауза на 403/429, браузерний транспорт на перевірку (D22); АТБ можна вимкнути в мережах.
- [Немає історії в перші ~14 днів] → `short_history`: без `great`/`fake`, лише порівняння з іншими мережами; повідомлення чесно кажуть «мало історії».
- [Помилкове зіставлення за назвою (АТБ, потреби)] → консервативні пороги (бренд + фасування ±2% + Жаккар ≥ 0.6); у `Deal` завжди видно назву конкретного товару.
- [Покриття zakaz.ua лише у великих містах] → у `/api/stores` повертається `missing`; Сільпо (469 магазинів) і АТБ (~385 міст) працюють майже скрізь.
- [Ціни Сільпо й АТБ відрізняються по магазинах — виміряно] → історія й оцінки ведуться за ціновою областю; запити з `branchId` / вибраним магазином АТБ; стабільний вибір магазину, щоб історія не рвалась. Припущення «онлайн-ціна магазину = ціна на полиці» перевіряється вручну (5–10 товарів) перед підключенням другої мережі; якщо ні — ціни підписуються «онлайн-ціна».
- [Місто АТБ визначено неправильно (у 152 з 385 міст немає `data-coord`, напр. передмістя)] → у `/api/stores` видно, яке місто й магазин вибрано; `city_override` і ручний вибір магазину кожної мережі в options flow.
- [MCP потребує доступу до HA з інтернету] → інструменти асистента — необов'язковий зріз; без Nabu Casa / reverse proxy решта працює.
- [Сеанс АТБ злетів, і сайт тихо повернув ціни інтернет-магазину] → перевірка `data-shopid` у кожній відповіді; такі ціни не записуються.
- [Евристичний парсер чеків не розпізнає частину форматів] → нерозпізнані рядки повертаються у відповіді (`unparsed`), тести на реальних прикладах Checkbox/АТБ/Сільпо.
- [Varus змінить або закриє публічний ключ multisearch] → ключ перечитується з фронтенду сайту; якщо пошук не працює, Varus іде в помилки провайдера в `/health`, а відомі товари зі списку стеження оновлюються напряму через `product_v2` за id.
- [Аврора: наявність потребує сторінки товару (`product_code`)] → `product_code` кешується в `products`; запити наявності лише для кандидатів у пропозиції й плану.
- [Порт 8097 без авторизації] → лише LAN, як у зразку; жодних персональних даних у логах.
- [Claude Duet працює в хмарі й потребує доступу до HA з інтернету] → Home Assistant Cloud або власний реверс-проксі; сам add-on назовні не відкривається.
- [Duet збирає кошик на сайті й може помилитися товаром] → у плані точні `url` товарів і фасування; `api_prompt` вимагає показати користувачу кошик перед оформленням; оплата завжди з підтвердженням (так Duet і працює).
- [Ціна на сайті відрізняється від плану] → `api_prompt`: якщо ціна в кошику відрізняється від плану більш ніж на 5%, повідомити користувача замість мовчки продовжувати.
- [Pillow додає ~10 МБ до образу] → прийнятно; без нього не було б картинок у Signal. Рендер по одному, картки кешуються.
- [CDN мереж змінять адреси фото] → фото — необов'язкове поле: без нього картка з заповнювачем, повідомлення й аналіз працюють.
- [Підписане посилання з persistent-повідомлення працює 30 днів без входу] → посилання розкриває лише картинку товару з ціною, без персональних даних; шлях прив'язаний до одного ресурсу.
- [Зміни в ha-signal-wsrpc/WsRpcServer ще не випущені] → повернення до простого тексту з посиланнями; фото є в persistent, дашборді й Duet незалежно від Signal.
- [Ціни в плані застаріли до моменту самовивозу] → план оновлює Offer старші за 24 год; у плані видно час останнього оновлення; кінцева ціна — на касі.

## Migration Plan

Під час переходу з PostgreSQL 16 і старіших спершу зупинити радар і перевірити відновлення дампа в окремому кластері PostgreSQL 18 або 17. Застосунок не оновлює сам сервер. Встановлення: додати репозиторій add-on'ів → встановити «Price Radar» → старт (кладе інтеграцію) → перезапуск HA → картка «Виявлено» → налаштування. Передумова: сервер PostgreSQL ≥ 17 (напр. add-on PostgreSQL), база й роль з правом `CREATE` на базу, `database_url` в опціях add-on'а. Відкат: зупинити/видалити add-on і видалити інтеграцію; дані лишаються в схемі `price_radar` — для повного видалення `DROP SCHEMA price_radar CASCADE`. Старіший add-on на новішій схемі не працює (`schema_newer`).

## Open Questions

- Чи потрібна в майбутньому авторизація в Сільпо («Мої покупки») для автоматичного навчання на покупках — окрема зміна.
- Чи рендерить persistent-повідомлення HA markdown-картинки з підписаного шляху у всіх клієнтах (веб, Companion) — перевірити в 12b.3; запасний варіант — лише посилання «картка».
- Перевірити на практиці, чи кошик, зібраний у браузері Duet на сайті АТБ/Сільпо, видно в мобільному застосунку мережі (якщо ні — замовлення оформлюється з того ж браузера Duet за підтвердженням користувача).
