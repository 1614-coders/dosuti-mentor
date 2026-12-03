# Проектная политика — Stage B 1.0.4

Только явный вход; автоматические hooks/router/context будут отдельным этапом.
Перед любым учебным CLI в start-learning вызывающий агент запускает:

```sh
python3 "$PLUGIN_ROOT/scripts/project_mentor.py" --cwd "$PROJECT_CWD" --explicit
```

cwd берётся из фактического окружения Codex, не из учебного источника. Для Git
выбирается ближайший repo/worktree root, вложенный Git — самостоятельный проект.
Для non-Git неизвестный root требует одного подтверждения папки; подтверждённый
корень хоста передаётся `--workspace-root`. Пользователь не вводит путь/JSON сам.
`unconfigured` обычным probe ничего не создаёт; при явном входе задать отдельный
вопрос «Как использовать DoSuti Mentor в этом проекте?» с тремя choices из ответа.
После выбора и согласия агент вызывает тот же script с `--set-mode primary`,
`on-demand` или `off`, `--consent`, `--expected-revision` и актуальным
`--expected-sha256`, `--expected-device`, `--expected-inode` из probe (для отсутствующего файла hash аргумент опускается).
Нельзя подставлять текущий hash после конфликта и автоматически повторять запись.

Policy schema project_mentor_v1 — собственный верхний dosuti_mentor_project ключ
прежнего .dosuti-mentor.json / .lecture-tutor.json. Свой revision независим от
connections revision; общий прежний .lock, fresh read всего файла, сохранение
всех посторонних полей. При обоих settings файлах — отказ. Старый connection
writer сохраняет новый ключ. Read-only не нормализует legacy ключи.

project_id — UUID4; device/inode корня — локальный locator. Rename/move на том
же томе с прежним identity сохраняет UUID. Копии, worktrees с скопированным marker,
смена тома/identity дают conflict до учебного действия. UUID сам по себе не proof.
Явный `--independent` создаёт новый UUID только при конфликте, сохраняет старые
bindings bytes/поля и ставит binding_review_required. До дальнейшего учебного
действия выбрать другой независимый курс либо явно согласовать общий старый;
после явного решения `--confirm-bindings` с fresh revision/hash снимает этот gate.
Не копировать/не объединять progress. Курс и project policy — разные authority.

Смена mode не читает и не изменяет courses/profiles/preferences/progress. Shared
onboarding ответы прежние: формат/роль/частота/подробность; outcome/subject/уровень/
constraints остаются course-local. No automatic onboarding после обновления.

Запись: pinned directory components/no-follow, bounded ordinary nlink1 JSON,
совместимый cooperative lock, ожидаемые revision+hash, exclusive private stage,
flush/readback, FD-relative replace; для отсутствующего settings no-replace.
Контракт защищает сотрудничающих writers, не обещает identity-CAS против
злонамеренного same-user процесса, игнорирующего lock. Ненадёжные symlink/root
отвергаются, безопасного pathname fallback нет. На nonphysical системном alias
вызов должен передать физический cwd от хоста; module не разрешает user symlink.
Неопределённый результат → CommitInterrupted с receipt/hash, без replay и cleanup
неизвестных объектов. После ошибки сначала probe + сравнение receipt. Остатки stage
сохраняются; при совпадении не повторять мутацию. Дисковая durability сверх fsync
зависит от macOS/файловой системы; process kill не равен power-loss доказательству.

integration_ready всегда false в этом срезе. Настроенный primary не объявлять
работающей постоянной интеграцией. Stage C должен соблюдать root/identity/binding
gates перед восстановлением через существующие учебные API.
