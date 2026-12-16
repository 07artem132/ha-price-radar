## ADDED Requirements

### Requirement: Сервіси архіву
Інтеграція SHALL реєструвати `price_radar.export_archive` (без полів) і `price_radar.import_archive` (`file` — ім'я файлу в `/share/price_radar/`), обидва `SupportsResponse.OPTIONAL`, з тайм-аутом запиту до add-on'а 120 с; відповідь сервісу — відповідь `POST /api/archive/export` чи `/api/archive/import`. Після успішного імпорту SHALL запитуватися оновлення даних. Помилка add-on'а (400, 404, 409) SHALL ставати `HomeAssistantError` з текстом помилки. Add-on SHALL мапити `share` з доступом на запис.

#### Scenario: Резервна копія з автоматизації
- **WHEN** автоматизація викликає `price_radar.export_archive` з `response_variable`
- **THEN** змінна отримує ім'я файлу й кількості записів

#### Scenario: Імпорт неіснуючого файлу
- **WHEN** викликано `price_radar.import_archive` з `file: nope.jsonl.gz`
- **THEN** сервіс завершується помилкою з текстом add-on'а, дані не оновлюються

### Requirement: Строк акції в атрибутах
Сенсор стеження SHALL мати атрибут `promo_until` (ISO-дата або null) найвигіднішої пропозиції.

#### Scenario: Акція зі строком
- **WHEN** найвигідніша пропозиція стеження має `promo_until = 2026-12-23`
- **THEN** атрибут сенсора `promo_until = "2026-12-23"`
