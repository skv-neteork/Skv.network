# Отчёт проверки межаккаунтовой изоляции и совместных проектов SKV Network

Дата: 2026-12-26  
Аудит и QA: сквозная проверка Account A vs Account B + приглашение бота чужого аккаунта в `joint_project` (`/api/v7/joint/*`).

## 1. Что проверено

1. **ASGI-граница авторизации (`V7AuthMiddleware`, `src/app/v7_auth.py`):**
   - Отклонение запросов без ключа / с невалидным ключом (`401`).
   - Принудительная перезапись `user_id` в query string и JSON-теле на владельца API-ключа (подмена `user_id=Account A` от имени Account B невозможна).
   - Блокировка прямого чтения чужих событий `GET /api/v7/event/{event_id}` и коротких tail-ID без префикса пользователя (`404`).

2. **Память (`account_memory`, `semantic` FTS5, `search_text`, `memory_v2_windows` L1/L2, `MultiTenantMetadataStore`):**
   - Изолированные per-account SQLite БД и HNSW-индексы.
   - Поиск от Account B (включая `lines=all` / `source="all"`, прямой `event_id` Account A, подбор `chain_id`) возвращает `0` записей Account A.

3. **Доска (`src/app/board.py`, `/api/v7/board`):**
   - Задачи, заметки, папки проектов, `pin`, `cleanup` изолированы в БД конкретного аккаунта.
   - Попытки Account B выполнить `done`/`remove`/`update`/`cleanup` по `item_id` и проекту Account A не затрагивают доску Account A.

4. **Диск (`T177`, `src/app/drive_files.py`, `src/app/drive_indexer.py`, `/api/v7/drive/*`):**
   - `drive_files`, `drive_chunks` и `drive_chunks_fts` (FTS5) хранятся в БД владельца.
   - Account B (даже при подборе `chain_id` и `file_id` Account A) получает пустой список, 0 результатов поиска и `error="not_found"` при чтении.

5. **Сейф и подключения (`T179`, `src/app/connections.py`, `src/app/vault_inject.py`, `src/app/routers/vault_router.py`):**
   - Подключения (`service_connections`), секреты (`vault_secrets`) и настройки Mode B (`user_connection_settings`) строго разделены по `owner_id`/`user_id`.
   - Одноразовый токен `/v/setup/<token>` сжигается атомарно (`used=1`) и не допускает повторного использования/перехвата.
   - Account B не может видеть, вызывать (`connections/call`), отключать подключения Account A или подставлять его секреты через `vault_inject`.

6. **Полный экспорт памяти (`T180`, `src/app/memory_export.py`, `src/app/routers/v7_memory.py`):**
   - ZIP-архив Account B содержит строго 0 данных Account A.
   - **Обнаружена и исправлена реальная уязвимость (IDOR)** — см. раздел 2.

7. **Фидбэк (`T178`, `src/app/feedback_store.py`, `/api/v7/feedback`):**
   - Обычный аккаунт Account B видит только собственные записи (`WHERE user_id=?`) и получает `403` (`PermissionError`) при попытке owner-only triage (`PATCH /api/v7/feedback/{id}`).

8. **Совместные проекты (`src/app/joint_projects.py`, `src/app/routers/v7_joint.py`):**
   - Проверен полный цикл: Account A создаёт проект → приглашает Account B → Account B принимает приглашение (получает отдельный `project_key` в **своём** аккаунте) → оба участника пишут и ищут общие события проекта (`[pj:...]`, hash-chained `audit_chain_ok=True`).
   - Проверены жёсткие границы при активном приглашении: `project_key` Account B видит **строго** только записанные в `jp_events` события проекта и не имеет доступа к личной памяти, доске, Диску (T177), Сейфу/подключениям (T179) и экспорту (T180) Account A.
   - Проверен мгновенный отзыв доступа (`revoke` и `leave`): сразу после отзыва Account B получает `403` на `joint/search`, `404` на `joint/projects/{pid}`, `bound_project()` становится `None`, а его прошлые записи скрываются из проектного поиска.

---

## 2. Найденные уязвимости и исправления

### [HIGH / IDOR] Отсутствие проверки владельца при скачивании ZIP-экспорта (`GET /api/v7/memory/export/{token}`)
- **Проблема:** `GET /api/v7/memory/export/{token}` в `src/app/routers/v7_memory.py` (строка 942) вызывал `memory_export.resolve_export_download(token)` без проверки того, что аутентифицированный пользователь (`_key_line(request, user_id)`) совпадает с `rec["user_id"]`. Любой аутентифицированный аккаунт Account B, получивший `token` Account A, мог скачать полный ZIP-экспорт памяти Account A по своему API-ключу (`200 OK`).
- **Исправление:**
  - `src/app/memory_export.py`: в `resolve_export_download(token: str, user_id: str | None = None)` добавлена строгая проверка совпадения `rec["user_id"]` с `user_id` (при несовпадении возвращается `None`).
  - `src/app/routers/v7_memory.py`: `memory_export_download` теперь извлекает `uid, _chain = _key_line(request, user_id)`, требует аутентификацию (`401`) и передаёт `user_id=uid` в `resolve_export_download(token, user_id=uid)`, возвращая `404` при несовпадении владельца (без оракула существования токена).

Других межаккаунтовых дыр или поломок в `joint_project` не обнаружено.

---

## 3. Тесты и точный вывод pytest

Добавлен комплексный тест: `tests/test_cross_account_isolation_and_joint_invite.py` (8 тестов, покрывающих все пункты выше).

Команда прогона:
```bash
/root/skv-core/runtime/mcp_venv/bin/pytest -q \
  tests/test_cross_account_isolation_and_joint_invite.py \
  tests/test_t155_joint_and_cubes.py \
  tests/test_t177_drive_indexing.py \
  tests/test_t179_connections.py \
  tests/test_t180_memory_export.py \
  tests/test_t75_tools_list_size.py
```

Точный вывод:
```text
.................................                                        [100%]
33 passed in 8.60s
```

Примечание по карте кода (Graphify): карта `/root/tools/graphify/out/graphify-out/graph.json` помогла быстро локализовать `joint_projects.py`, `v7_joint.py`, `connections.py`, `multi_tenant_store.py`, `v7_core.py`, `tools_board.py`, `tools_drive.py` без сканирования всего репозитория.
