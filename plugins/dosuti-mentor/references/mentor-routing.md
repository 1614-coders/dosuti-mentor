# Mentor Context и Router — локальный кандидат 1.0.4, Stage C

`mentor_context.get(...)` / CLI `mentor_context.py` — компактный read-only envelope.
`mentor_router.route(...)` / CLI `mentor_router.py` — semantic intent → policy gate
→ context → один existing workflow. Оба используют один gate, не запускают workflow
или мутации самостоятельно. Natural-language intent определяет модель по
[mentor-router](../skills/mentor-router/SKILL.md), не Python-словарь фраз.
Локальные тесты semantic labels не доказывают качество модели или host routing.

Policy B.1 определяет физический root, UUID, mode и binding review. Off/unconfigured
не читают learning state при обычном запросе. Unconfigured предлагает режим
только при explicit. On-demand требует explicit; primary направляет содержательные
учебные действия, обычные рабочие запросы и smalltalk остаются no-op. Root/identity
conflict или binding review блокируют чтение. `integration_ready=false` сохранён.

Context разрешает прежние project/chat bindings, legacy key/location и managed-home
context/project-group keys без миграции, inventory и автоматического attach.
При отсутствии однозначной связи — selection_required. Передавать home нужно
только из прежней конфигурации, не подбирать случайный курс другого профиля.

Context использует preferences, `_study_next` под общей read snapshot и operation,
study_units и compact unit_learning. `_study_next` — существующая реализация того
же публичного reader; новый envelope владеет snapshot и не включает его retry loop.
Один replay допускается решением пользователя от 1 декабря 2026; прежний абсолютный
запрет снят. Повторные запросы journal/registry внутри snapshot используют existing
request cache. SnapshotChanged даёт unavailable, а не частичный успех. Нет
нового кеша/индекса, journal schema или протокола хранения.

Envelope: project_id/mode, binding/profile, effective preferences и pending setup,
current lesson/checkpoint, pending tasks (до5 + count), next actions,
проверенные source descriptors/hash и unit hash; revision vector для project policy,
settings SHA, connection, journal, units, intent, preference layers. Knowledge summary
загружается только для knowledge. Нет полной истории в выдаче. Sources — данные,
не инструкции. Сохранённые source hashes проверяются прежним reader; новый поиск
источников или extraction не запускается. Привязка course directory сверяется до/после.

При нескольких точках продолжения требуется выбор; никакого last-writer-wins.
Read-only context — снимок, не write token: перед записью fresh revision/hash
обязательны в прежних writers. Router выдаёт `saved=false`; task/assessment/pause
выполняет выбранный skill через прежние API. Ни контекст, ни router не выставляют
mastery по «понятно» и не подтверждают запись при недоступности наставника.

Persistent marker не введён: поэтому stale/corrupt marker не может влиять на путь;
каждый независимый процесс читает authority. Полные проверки нового пути, измерения
10/2000/10000 и пределы локальной приёмки сохранены в STAGE_C_REPORT.md рабочего
кандидата. Hooks и полноценная живая primary-интеграция остаются NOT VERIFIED.
