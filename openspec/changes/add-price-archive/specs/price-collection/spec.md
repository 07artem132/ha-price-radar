## ADDED Requirements

### Requirement: Заявлений строк акції
Провайдер SHALL заповнювати `Offer.promo_from` і `Offer.promo_until` (дати за Europe/Kyiv, кожна може бути null), лише коли поточна ціна акційна (`old_price` не null) і мережа віддає строк: Varus — `special_price_from_date`/`special_price_to_date`; Сільпо — `startAt`/`stopAt` тієї акції з `promotionsDetails`, чия ціна збігається з поточною, де `promo_until` — останній день перед `stopAt`; zakaz.ua — `discount.due_date` як `promo_until`. Інші провайдери SHALL лишати обидва поля null. Строк SHALL зберігатися з пропозицією й віддаватися в `Offer` API; MUST NOT записуватися в історію цін і MUST NOT створювати точок за минулі дні.

#### Scenario: Акція Varus зі строком
- **WHEN** Varus віддає `special_price` 54.90, `price` 69.90, `special_price_from_date` 2026-12-10 і `special_price_to_date` 2026-12-23
- **THEN** пропозиція має `promo_from = 2026-12-10`, `promo_until = 2026-12-23`

#### Scenario: Кінець акції Сільпо за UTC
- **WHEN** акція Сільпо з поточною ціною має `stopAt` `2026-12-24T22:00:00Z`
- **THEN** `promo_until = 2026-12-24`

#### Scenario: Без акційної ціни
- **WHEN** zakaz.ua віддає `discount.due_date`, але `old_price` пропозиції null
- **THEN** `promo_until = null`

#### Scenario: Встановлення посеред акції
- **WHEN** перший скан бачить акцію з `promo_from` 10 днів тому
- **THEN** в історії цін одна точка за сьогодні
