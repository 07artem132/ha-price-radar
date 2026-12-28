## ADDED Requirements

### Requirement: Сховище PostgreSQL і міграції
Add-on SHALL зберігати всі дані, крім кешу фото й карток, у PostgreSQL ≥ 17 за опцією `database_url`, у власній схемі `price_radar`. Основна версія — PostgreSQL 18. На PostgreSQL 16 і старіших add-on, автономний збирач і команда перенесення історії SHALL NOT створювати схеми, писати дані чи запускати збір. При старті add-on SHALL застосовувати відсутні міграції по черзі, кожну в окремій транзакції під advisory-блокуванням, і не запускати скан, доки міграції не завершені. `GET /health` SHALL завжди відповідати HTTP 200 з полями `database` (`ok`, `unavailable`, `migration_failed`, `schema_newer`, `version_unsupported`) і `schema_version`. Якщо версія схеми в БД новіша за відому add-on'у, add-on SHALL NOT писати в БД і SHALL NOT сканувати.

#### Scenario: Перший старт на порожній БД
- **WHEN** add-on стартує з `database_url` на порожню базу
- **THEN** `/health` повертає `database: "ok"` і `schema_version`, що дорівнює номеру останньої міграції, а `GET /api/watchlist` — порожній список

#### Scenario: Два екземпляри стартують одночасно
- **WHEN** два процеси add-on'а одночасно стартують на тій самій порожній БД
- **THEN** обидва `/health` повертають `database: "ok"` з однаковим `schema_version`

#### Scenario: Міграція завершилась помилкою
- **WHEN** наступна міграція падає з помилкою SQL
- **THEN** її транзакцію відкочено, `/health` повертає `database: "migration_failed"` і номер останньої успішної міграції в `schema_version`, скан не запускається

#### Scenario: Схема новіша за add-on
- **WHEN** add-on старішої версії стартує на БД, де застосовано міграцію, якої він не знає
- **THEN** `/health` повертає `database: "schema_newer"`, скан не запускається, дані в БД не змінюються

#### Scenario: Застарілий сервер
- **WHEN** `database_url` вказує на PostgreSQL 16 або старіший сервер
- **THEN** `/health` повертає `database: "version_unsupported"`, схема не створюється, міграції не застосовуються, запит скану повертає HTTP 503. Спроба підготувати архів або перенести історію на такому сервері завершується помилкою до запису

### Requirement: Недоступна БД — штатний стан
Процес add-on'а SHALL стартувати й без БД і повторювати підключення з наростаючою паузою до 60 с. Поки `database` не `ok`, ендпоінти даних, крім `/health` і `/api/chains`, SHALL повертати HTTP 503 з `{"error": "database_unavailable"}`, а запланований скан SHALL пропускатися без запитів до мереж. Після відновлення робота SHALL продовжуватися без перезапуску, а пропущений скан SHALL виконуватися один раз.

#### Scenario: Старт раніше за PostgreSQL
- **WHEN** add-on стартує, а сервер PostgreSQL ще не приймає з'єднань
- **THEN** процес працює, `/health` повертає HTTP 200 з `database: "unavailable"`, `GET /api/watchlist` — 503, а щойно сервер запрацював, `/health` показує `database: "ok"` без перезапуску add-on'а

#### Scenario: Порожній `database_url`
- **WHEN** add-on стартує без заданого `database_url`
- **THEN** процес працює, `/health` повертає `database: "unavailable"`, а лог містить підказку вказати `database_url` в опціях add-on'а

#### Scenario: БД недоступна під час скану
- **WHEN** о 08:00 настав час скану, а сервер PostgreSQL не відповідає до 09:00
- **THEN** о 08:00 скан пропущено без жодного запиту до мереж, а після відновлення виконано один наздоганяльний скан

### Requirement: Пароль БД не розкривається
Пароль з `database_url` SHALL NOT потрапляти в логи, `/health` і відповіді API.

#### Scenario: Пароль не в логах
- **WHEN** з'єднання з `postgresql://radar:secret@db:5432/ha` не вдалося
- **THEN** у лозі й у `/health` немає рядка `secret`
