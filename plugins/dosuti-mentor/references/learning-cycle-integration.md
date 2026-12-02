# Проектное подключение и учебный цикл — кандидат 1.0.4, Stage D

Программный координатор `scripts/learning_cycle.py` объединяет прежние API,
не заменяя учебные writers. Его `connect` — явная настройка проекта, а не
обычное продолжение. Обычная работа идёт через mentor-router/`continue` без
каталога, onboarding или чтения AGENTS. Живая загрузка сигнала хостом и primary
остаются NOT VERIFIED; `integration_ready=false` не превращается в true от записи файла.

## Явное подключение

1. `--action connect --project <physical cwd> --workspace-root <confirmed root>
--chat <real host ID> --home <selected managed home>`: если policy отсутствует,
только выбор трёх modes, без создания курса и знакомства. Root нельзя подтверждать
фиктивно. Не выдумывай chat ID; отдельную авторизацию не запускать.
2. После выбора пользователя `choose-mode` с `--accepted-file` свежего connect JSON
или policy JSON и `--consent`. Ревизия/hash/directory сверяются прежним writer.
Off — без знакомства/курса; не обещай автоматического запуска наставника.
3. Для включённого режима предложи `signal-preview`: покажи точные before/after,
путь и предел cooperative editing. Не публикуй без отдельного согласия на preview
и `--cooperative`. `signal-apply --accepted-file <preview> --consent --cooperative`
выполняет metadata/backup/native checks; receipt=confirmed относится только к файлу,
не к поведению модели. При отказе primary остаётся настроенным, но интеграция
не объявляется готовой. Не меняй чужой override и не переключай mode молча.
4. Повторный connect восстанавливает прежний binding/profile/preferences без
знакомства. При отсутствии binding покажи каталог только явно; `choose-course`
с прежним menu/revision, choice existing/new и consent. Предложение курса не
является согласием на создание. Существующий курс можно выбрать явно; нет подходящего
— согласуй новый, не ищи автоматически во всём DATA_ROOT.
5. Восемь прежних вопросов не меняются. Режим проекта — отдельный выбор, не девятый
вопрос. Для нового курса сначала outcome/subject/self_assessment/constraints;
известные general learning_format/assistant_role/check_frequency/explanation_detail
и язык переиспользуются. Предложи keep/change; при change — только выбранные
вопросы, без повторного полного знакомства. `preferences` использует прежние settings
с expected revision. Answer records и runtime `--set` — прежние разные поля:
передавай явные согласованные runtime updates, не придумывай новую шкалу/оценку.
Общие изменения существующего профиля распространяются прежним shared API;
course_setup overrides сохраняются локально, не меняют чужой курс.

## Проектный сигнал и recovery

Блок AGENTS имеет стабильные маркеры и имя mentor-router, не содержит student/course/
progress или путей к cache версии. On-demand/primary читают актуальную policy; off
явно запрещает учебные операции. Смена включённых modes не меняет блок. Для off
preview удаляет только точно опознанный неизменённый свой блок; пустой AGENTS не
удаляется автоматически. Unknown/partial/duplicate block, override, symlink,
hardlink/FIFO, metadata mismatch или stale preview дают отказ.

Это macOS backend на основе A.2: pinned parent FDs, no-follow/nonblocking leaf,
проверенный backup в private managed-home/project-integration-backups вне проекта,
exclusive stage, native metadata copy (mode/uid/gid/ACL/xattrs/flags/mtime), fsync,
readback. Новое создание: existing move_exclusive/RENAME_EXCL; существующий файл:
FD-relative replace под общим .dosuti-agents.lock с fresh snapshot comparison.
Inode/ctime при собственной замене закономерно меняются; это не сохраняемые права.
Atime может меняться от чтения. Не обещай power-loss durability или защиту от
редактора того же пользователя, игнорирующего advisory lock между check и replace.

При PublicationError сохрани primary cause/cleanup_errors/receipt. Не заявляй
чистый успех и не выполняй автоматический replay/rollback/удаление остатков.
`signal-restore` требует отдельного согласия и receipt: target и backup обязаны
совпасть по identity/hash/metadata с записью. После чужой правки — отказ, без
потери данных. Если исходный файл отсутствовал, не удалять AGENTS через recovery:
использовать точный preview удаления своего блока; пустой файл может остаться.
Backups/receipts не удаляются автоматически. Settings/policy и AGENTS публикуются
разными подтверждёнными операциями, не объявляются общей атомарной транзакцией.

## SQL без учебника и продолжение

Каталог готовых материалов может быть not_configured/неподходящим. Допустим честный
model_knowledge с role=assistant и локальным snapshot; не придумывать ссылки или
независимую проверку. learning_program сохраняет proposal; только explicit
learning_intent accept с fresh revision создаёт принятый plan.

`next` может предложить unit из ещё актуальной принятой curriculum, если нет
незавершённого занятия. `proposed_next_lesson` — предложение, не запись о начале
и не mastery. Active lesson не завершается автоматически. Existing teach-unit
создаёт lesson_context и practice через прежние API. Task сначала сохранить и
проверить результат, затем выдать. Assessment — только после фактического ответа.
Одно «понятно» — не доказательство освоения. Pause/checkpoints и всё pending/history
по-прежнему принадлежат существующим learning journals, не новому файлу.

После нового процесса/чата получить fresh context; before write existing lock/CAS
проверяют revision/unit hash. Stale A после записи B обязан отказать и перечитать.
Программные subprocess tests не подтверждают semantic inference, загрузку AGENTS,
trust/hooks или автоматическое следование навыку живым Codex. Живая приёмка отдельно.
