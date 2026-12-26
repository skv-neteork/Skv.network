# Отчёт по реализации T182 — Personal Telegram (MVP v0.1)

**Статус:** Готово, все целевые тесты зелёные (`33 passed in 5.82s`)  
**Спецификация:** `docs/spec_t182_telegram_personal.md`  
**Прод / Git:** `git push` не выполнялся, прод-контейнеры не перезапускались.

---

## 1. Что реализовано

Реализован контур опционального подключения личного Telegram (MTProto) к SKV Network в рамках существующего лимита **16 публичных MCP-инструментов** и 0 новых параметров в `tools/list`:

- **Закрытый Opt-In и согласие (`src/app/telegram_store.py`, `src/app/connections.py`, `src/app/routers/telegram_router.py`):**
  - Двухуровневый allowlist (`SKV_TG_PERSONAL_ALLOWLIST` + таблица `tg_account_allowlist`, fail-closed `403`).
  - Жёсткий запрет Mode B (`secret_value`/`password`/`username`) для `protocol="telegram"`.
  - Пошаговый браузерный визард `/v/setup/<token>` (`send-code` → `verify-code` → опциональный `verify-2fa` → выбор whitelist → `complete`), хранение промежуточного состояния только в RAM (`_TG_AUTH_FLOWS`), `StringSession` шифруется в Vault (`AES-256-GCM`, `allowed_domains=[]`).
  - Мгновенный отзыв `revoke` с вызовом `LogOutRequest`, удалением секрета из Vault и обнулением шифртекстов черновиков.
- **Серверный on-demand MTProto-воркер (`src/app/telegram_worker.py`):**
  - Эфемерный клиент (`device_model="SKV Assistant"`, `receive_updates=False`, без `.session` на диске), fail-closed egress-прокси (`SKV_TG_REQUIRE_PROXY=1` → `503`).
  - Маршрутизация агентских вызовов через `vault_inject(connection="telegram_personal", path="/status|/chats|/messages|/drafts|/drafts/cancel")`.
  - Двухфазная отправка `draft -> HumanConfirmProof -> send` с атомарным CAS и очисткой шифртекста после отправки.
- **Каркас безопасности ДО LLM (`src/app/telegram_guard.py`, `src/app/rest_turn.py`, `src/app/routers/v7/memory_remember.py`):**
  - Системный `DENY_LIST` (`777000`, `@BotFather`, банковские/финтех/крипто/auth-боты, `Saved Messages`) с абсолютным приоритетом `DENY > ALLOW`.
  - Regex-редакция OTP/2FA/токенов/карт и обёртка `<untrusted_telegram_message>`, которая скраббится на сервере перед записью в долгую память SKV.
- **Антифрод, Circuit Breaker и алерты (`src/app/telegram_antifraud.py`, `ops/evolver.py`):**
  - `tg_identity_ledger` (защита от сброса возраста `<14` дней и привязки к разным `owner_id`).
  - Лесенка лимитов `new` (8/24ч, 0 незнакомцам) / `verified` (40/24ч, 3 незнакомцам/24ч).
  - Circuit breaker (сходство/дубликаты, всплески частоты, `PeerFloodError` / `FloodWaitError`) → мгновенный `FREEZE` (`423 Locked`), отмена черновиков, email-алерт владельцу через `app.security.resend_post` (с дедупликацией 6ч) и сводка `tg_security_since` в утреннем дайджесте `ops/evolver.py`.

### Исправления в финальном прогоне

1. **`src/app/telegram_antifraud.py` (`shingle_signature`, `jaccard_similarity`):**
   - Прежняя формула `len(sa & sb) / len(sa | sb)` на обрезанных bottom-32 сигнатурах двойным образом занижала сходство (`0.778 < 0.80` при точном Жаккаре `0.852`).
   - Увеличена ёмкость компактной сигнатуры до `max_hashes=64` и применён несмещённый bottom-k MinHash-оценщик `|S_A ∩ S_B ∩ bottom_k(S_A ∪ S_B)| / k` (для полных множеств `< 64` шинглов вычисляется точный Жаккар).
2. **`src/app/vault_inject.py` (`inject`):**
   - Проверка `allowed_domains` (`DomainNotAllowed`) перенесена **до** DNS-резолва `_private(parsed.hostname)` (консистентно с `inject_connection` и инвариантом 0.3 спецификации). Это гарантирует детерминированный `DomainNotAllowed` при попытке HTTP-эксфильтрации `tg_session_*` без лишнего DNS-запроса, сохраняя SSRF-проверку `_private()` перед любым разрешённым исходящим запросом.
3. **`tests/test_t182_telegram_personal.py`:**
   - В `test_circuit_breaker_similarity_burst_peer_flood_and_owner_email_alert` модуль `ops/evolver.py` загружается явно по пути через `importlib.util.spec_from_file_location`, что устранило конфликт имён с `tests/evolver.py` при совместном запуске нескольких тест-файлов в одном процессе `pytest`.

---

## 2. Изменённые и добавленные файлы

**Добавлены:**
- `src/app/telegram_store.py`
- `src/app/telegram_guard.py`
- `src/app/telegram_antifraud.py`
- `src/app/telegram_worker.py`
- `src/app/routers/telegram_router.py`
- `tests/test_t182_telegram_personal.py`
- `docs/spec_t182_telegram_personal.md`
- `docs/report_t182_telegram_personal.md`

**Изменены:**
- `src/app/connections.py`
- `src/app/vault_inject.py`
- `src/app/routers/vault_router.py`
- `src/app/main.py`
- `src/app/rest_turn.py`
- `src/app/routers/v7/memory_remember.py`
- `src/app/routers/v7_memory.py`
- `src/app/account_purge.py`
- `src/app/memory_export.py`
- `src/app/mcp_public_tools.py`
- `mcp/mcp_skv.py`
- `ops/evolver.py`
- `src/requirements.txt`

---

## 3. Результаты прогона pytest

Команда:
```bash
timeout 30 /root/skv-core/runtime/mcp_venv/bin/pytest -q \
  tests/test_t182_telegram_personal.py \
  tests/test_t179_connections.py \
  tests/test_t75_tools_list_size.py \
  tests/test_mcp_public_sync.py \
  tests/test_cross_account_isolation_and_joint_invite.py
```

Итог:
```text
.................................                                        [100%]
33 passed in 5.82s
```

Пофайловая разбивка (все с `timeout 30`, exit code `0`):
- `tests/test_t182_telegram_personal.py`: `12 passed in 1.49s`
- `tests/test_t179_connections.py`: `3 passed in 0.23s`
- `tests/test_t75_tools_list_size.py`: `8 passed in 1.33s`
- `tests/test_mcp_public_sync.py`: `2 passed in 0.17s`
- `tests/test_cross_account_isolation_and_joint_invite.py`: `8 passed in 5.42s`

*Примечание по карте кода (Graphify):* в этой задаче карта не использовалась, т.к. точные файлы и строки падений были указаны в задании и трейсбеках `pytest`.
