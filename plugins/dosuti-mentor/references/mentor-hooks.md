# Лёгкий проектный hook · macOS

`hooks/hooks.json` содержит только SessionStart и UserPromptSubmit. Portable manifest указывает файл через extensions.com.openai.hooks; compatibility manifest — через hooks. Это вариант discovery, проверенный в Stage A/A.2. Команда `/usr/bin/python3 -B "${PLUGIN_ROOT}/scripts/mentor_hook.py"`, timeout 2 секунды, additionalContextLimit 1000. Никаких фоновых процессов, сети или установки.

Handler получает ограниченный JSON event из stdin, проверяет имя события и абсолютный cwd. Выполняется только прежний `mentor_context.policy` → `project_mentor.probe`, без придуманного workspace-root. Ответ — hookSpecificOutput с hookEventName и ограниченным additionalContext. Prompt/session/transcript не анализируются и не сохраняются; технический журнал hook не ведётся. Неподдерживаемый event, повреждённые settings, symlink/FIFO, identity conflict или неподтверждённый root не превращаются в primary.

- primary: сигнал направляет учебный запрос в существующий [mentor-router](../skills/mentor-router/SKILL.md); обычная работа и общение не загружают learning state.
- on-demand: тот же router только при явном обращении к наставнику.
- off: не читать учебное состояние и не запускать обучение.
- unconfigured: только при явном подключении предложить прежние три режима через [start-learning](../skills/start-learning/SKILL.md), без автоматического знакомства или создания курса.

Сам hook не вызывает router, не выбирает skill по тексту запроса и не читает mentor_context.learning: семантика запроса и последующий контекст остаются у единого [workflow](mentor-routing.md). Нет второго словаря/маршрутизатора или кеша прогресса. Режим читается заново на каждом событии; перед записью прежние workflows проверяют fresh revision/hash.

Управляемый AGENTS.md и его публикация/восстановление не меняются. Hook его не читает и не перезаписывает. Ошибка проверки policy даёт диагностический exit2 без raw data; нет retry/fallback, ложного успеха или автосохранения.

**Bundled configuration и локальные subprocess tests не доказывают discovered/trusted/executed в живом Codex.** Primary остаётся integration_ready=false. Доверие точной команде, changed-definition review, context injection, реальные startup/resume/compact/prompt events и политика timeout/error хоста проверяются отдельно, штатными механизмами и только по разрешению. Кандидат не следует устанавливать для имитации этой проверки.
