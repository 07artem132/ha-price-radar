## ADDED Requirements

### Requirement: Add-on встановлює інтеграцію
Add-on SHALL за опцією `install_integration` (за замовчуванням увімкнена) копіювати інтеграцію `price_radar` у `/homeassistant/custom_components/price_radar`, якщо вона відсутня або відрізняється, і в цьому разі створювати persistent-повідомлення `price_radar_restart` з посиланням на перезапуск HA. Інтеграція SHALL прибирати це повідомлення під час завантаження і показувати Repairs-проблему `restart_required` з кнопкою перезапуску, якщо версія на диску відрізняється від завантаженої.

#### Scenario: Оновлення add-on'а
- **WHEN** add-on нової версії стартує і файли інтеграції відрізняються
- **THEN** файли замінено, створено повідомлення `price_radar_restart`, а після перезапуску HA повідомлення зникає

### Requirement: Контракт HTTP API add-on'а
Add-on SHALL віддавати в `GET /health` поле `api_version` (ціле число). Інтеграція SHALL працювати з add-on'ом лише через один клієнт API і перевіряти `api_version`: якщо він більший за підтримуваний інтеграцією, SHALL показувати Repairs-проблему `api_version_unsupported` з порадою оновити інтеграцію, а якщо менший або `/health` повертає `database: "schema_newer"` — `addon_outdated`; якщо `/health` повертає `database: "unavailable"` довше за 30 хв — `database_unavailable`. Відповіді API SHALL відповідати типам Offer, Evaluation, `Deal`, `Watch`, Store, History, Plan, описаним у дизайні; приклади відповідей SHALL зберігатися як спільні фікстури, на яких перевіряються і add-on, і інтеграція.

#### Scenario: БД add-on'а недоступна
- **WHEN** `/health` повертає `database: "unavailable"` довше за 30 хв
- **THEN** створено Repairs-проблему `database_unavailable` з порадою перевірити add-on PostgreSQL і `database_url`; після відновлення проблема зникає сама

#### Scenario: Новіший API
- **WHEN** `/health` повертає `api_version: 3`, а інтеграція підтримує 2
- **THEN** створено Repairs-проблему `api_version_unsupported`, а сенсори показують останні відомі дані

### Requirement: Discovery і налаштування
Add-on SHALL публікувати Supervisor discovery `price_radar` з `{host, port: 8097}`. Інтеграція SHALL підтримувати discovery (`hassio`) і ручне введення URL add-on'а з перевіркою `GET /health`, дозволяти лише один екземпляр і запитувати: `radius_km`, `chains` (з `GET /api/chains`; порожньо = усі, включно з Авророю та EVA), `todo_entity` (необов'язково), `pickup_todo_entity` (необов'язково; список для планів самовивозу, за замовчуванням — `todo_entity`), `notify_target` (необов'язково; вибір зі списку notify-сутностей і legacy-сервісів `notify.*`, за замовчуванням `notify.rozumnii_dim`, якщо така сутність існує, інакше порожньо), `min_real_discount`, `quiet_hours` (за замовчуванням 22:00–08:00). Ці параметри SHALL змінюватися через options flow, після чого інтеграція перезавантажується й повторно надсилає `POST /api/settings` з координатами HA.

#### Scenario: Знайдено add-on
- **WHEN** add-on запущено і інтеграція ще не налаштована
- **THEN** у HA з'являється картка «Виявлено: Ціновий радар», підтвердження веде до кроку налаштувань

#### Scenario: Add-on недоступний
- **WHEN** користувач вводить URL, за яким `GET /health` не відповідає
- **THEN** форма показує помилку `cannot_connect`

### Requirement: Керування з UI
Options flow SHALL мати пункти:
- «Додати товар» (запит → вибір із результатів `GET /api/search` або варіант «будь-який товар: <запит>» → `POST /api/watchlist`);
- «Видалити зі стеження» (вибір із `GET /api/watchlist` → `DELETE`);
- «Прибрати хибний відповідник» (стеження → його відповідники чи кандидати → `POST /api/watchlist/{id}/reject`);
- «Імпорт чека» (текст чека або посилання Checkbox → `POST /api/receipts`, показ розпізнаних позицій);
- «Магазини» (місто дому та вибір магазину кожної мережі вручну з `GET /api/stores?chain=<id>&all=true` або «найближчий»).

#### Scenario: Додати конкретний товар
- **WHEN** користувач шукає «гречка» і обирає «Крупа гречана Ситий двір ядриця — 109.00 ₴ (Сільпо)»
- **THEN** створюється стеження виду `product` з відповідним `product_key`, і після оновлення з'являється сенсор цього товару

#### Scenario: Імпорт чека з UI
- **WHEN** користувач у пункті «Імпорт чека» вставляє посилання `https://check.checkbox.ua/<uuid>`
- **THEN** форма показує розпізнані позиції, а покупки враховуються в статистиці стеження

### Requirement: Сутності
Інтеграція SHALL створювати пристрій «Ціновий радар» із сенсорами: `deals` (кількість вигідних пропозицій, атрибут зі списком до 20 шт.), `fake_discounts` (кількість фейків, атрибут зі списком і поясненнями), `last_scan` (timestamp), і по сенсору на кожне активне стеження (стан — ціна найкращої пропозиції в UAH, атрибути — вердикт, реальна і заявлена знижка, звична і мінімальна ціна, мережа, магазин, ціна за одиницю, пояснення, посилання, `last_seen`, статистика покупок). Сенсори стеження SHALL додаватися і видалятися динамічно разом зі списком стеження. Сенсор стеження SHALL мати `entity_picture` = фото найкращої пропозиції (`image`), а елементи списків `deals` і `fake_discounts` — `image_url`, `product_url`, `chart_path` і `card_path`. Великі атрибути зі списками SHALL виключатися з recorder (`_unrecorded_attributes`).

#### Scenario: Стеження видалено
- **WHEN** стеження видалено з add-on'а
- **THEN** після наступного оновлення його сенсор видалено з реєстру сутностей

#### Scenario: Фото товару на сенсорі
- **WHEN** найкраща пропозиція для стеження — гречка в Сільпо з `image`
- **THEN** сенсор має `entity_picture` з адресою фото images.silpo.ua

#### Scenario: Товар зник з каталогу
- **WHEN** товар зі стеження не знайдено в останньому скані
- **THEN** сенсор показує останню відому ціну з атрибутом `last_seen`, а не стає `unavailable`

### Requirement: Медіа через HA
Інтеграція SHALL реєструвати HTTP-view `/api/price_radar/media/{kind}/{ref}` (`requires_auth=True`, `kind` ∈ `image`, `chart`, `card`), що проксіює відповідно `GET /api/image/{product_key}`, `/api/chart/{product_key}.png` (з `store_id`, `days`) і `/api/deals/{deal_id}/card.png` add-on'а з `Cache-Control: private, max-age=3600`. Доступ без токена SHALL бути можливим лише за підписаним шляхом (`async_sign_path`), бо браузер не додає токен до `<img>`. Add-on (порт 8097) назовні не відкривається.

#### Scenario: Картинка в повідомленні
- **WHEN** браузер відкриває persistent-повідомлення з підписаним шляхом картки
- **THEN** HA повертає PNG з add-on'а без додаткового входу

#### Scenario: Без підпису
- **WHEN** хтось без сесії HA запитує `/api/price_radar/media/card/<deal_id>` без підпису
- **THEN** відповідь 401

### Requirement: Оновлення і стійкість
Інтеграція SHALL опитувати add-on кожні 30 хв (`/health`, `/api/deals`, `/api/watchlist`, `/api/stores`), при тимчасовій помилці тримати останні дані до 6 год і повторювати запит через 2→5→10→15 хв. Якщо задано `todo_entity`, інтеграція SHALL читати пункти через `todo.get_items` (status `needs_action`, з `description`), надсилати `POST /api/shopping` лише при зміні переліку і реагувати на зміну стану todo-сутності з debounce.

#### Scenario: Add-on тимчасово впав
- **WHEN** add-on недоступний 20 хв
- **THEN** сенсори показують останні дані, інтеграція повторює запити з наростаючим інтервалом

#### Scenario: Додано пункт у список покупок
- **WHEN** у todo-список додано «сир»
- **THEN** протягом хвилини add-on отримує оновлений перелік і створює потребу «сир»

#### Scenario: Пункт змінено без зміни лічильника
- **WHEN** невиконаний пункт перейменовано або змінено його опис, але кількість невиконаних пунктів лишилася попередньою
- **THEN** add-on отримує оновлений перелік

### Requirement: Сервіси
Інтеграція SHALL реєструвати сервіси: `price_radar.search` (повертає відповідь, `SupportsResponse.ONLY`), `price_radar.add_watch`, `price_radar.remove_watch`, `price_radar.reject_match`, `price_radar.import_receipt` (повертає розпізнані позиції, `SupportsResponse.OPTIONAL`), `price_radar.scan_now`. Після змін списку стеження чи імпорту чека SHALL запитуватись оновлення даних.

`search` приймає `query` і необов’язковий `chain` та повертає `offers` і `errors`. `add_watch` SHALL приймати один із `product_key` (конкретний товар) або `query` (потреба). `remove_watch` і `reject_match` приймають `watch_id`, а `reject_match` також потребує `product_key`. `scan_now` SHALL запускати позачерговий скан, якщо інший ще не триває, і не чекати на його завершення.

#### Scenario: Пошук з автоматизації
- **WHEN** автоматизація викликає `price_radar.search` з `query` і `response_variable`
- **THEN** змінна отримує пропозиції та помилки окремих мереж

#### Scenario: Зміна стеження з автоматизації
- **WHEN** автоматизація викликає `price_radar.add_watch`, `price_radar.reject_match` або `price_radar.remove_watch`
- **THEN** інтеграція передає зміну до add-on'а та запитує оновлення сенсорів після успіху

#### Scenario: Позачерговий скан з автоматизації
- **WHEN** автоматизація викликає `price_radar.scan_now`
- **THEN** add-on запускає скан, якщо інший ще не триває; сервіс повертається одразу, а інтеграція чекає завершення у фоновому режимі не довше 10 хвилин і запитує оновлення сенсорів, не чекаючи планового опитування

#### Scenario: Скан після зміни стеження або магазинів
- **WHEN** користувач додає стеження чи змінює вибір магазинів у Home Assistant
- **THEN** add-on запускає скан із новими даними, після якого інтеграція запитує оновлення сенсорів, не чекаючи планового опитування

#### Scenario: Імпорт чека з автоматизації
- **WHEN** викликано `price_radar.import_receipt` з `url: https://check.checkbox.ua/<uuid>`
- **THEN** сервіс повертає розпізнані позиції, а дані інтеграції оновлюються
