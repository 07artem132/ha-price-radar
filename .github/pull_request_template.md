## Зріз
<!-- напр. 1a. Налаштування → магазини поруч через zakaz.ua -->

## Задачі
<!-- номери з tasks.md, позначені [x] у цьому PR; HITL — що лишилось на ручну перевірку -->
- [ ] …

## Сценарії spec
<!-- capability / сценарій → тест -->
- …

## QUESTIONS.md
<!-- Q<N> [Прийнято за замовчуванням|Блокує] або «немає» -->

## Зміни плану
<!-- які артефакти OpenSpec змінено й чому, або «немає» -->

## Перевірки
- [ ] `openspec validate add-price-radar --strict`
- [ ] `openspec validate add-price-archive --strict`
- [ ] `python -m compileall -q price_radar`
- [ ] `pytest -q` у WSL з PostgreSQL: <кількість пройдених / пропущених>
- [ ] гілка містить свіжий `main`, `ci-ok` зелений
