# Legal Docs Browser Connector (`legal-docs`)

Локальный браузерный плагин и автономный CLI-инструмент для работы с правовыми веб-сервисами из ИИ-агентов (**Hermes Agent**, **Claude Code**, **Codex CLI**, **OpenCode**, **Cursor** и др.) или напрямую из терминала.

Инструмент запускает обычный headless-браузер (Playwright + Chromium) локально на машине пользователя, использует его собственный локально настроенный аккаунт и сохраняет выбранные пользователем документы в локальную папку в форматах **DOCX**, **Markdown** или **PDF** с каталогом и проверкой дубликатов.

---

## Правовой дисклеймер и условия использования

> **Важно:** этот репозиторий содержит только независимый нейтральный технический инструмент. Он не аффилирован ни с одной справочно-правовой системой, не содержит встроенных адресов, учётных данных или средств обхода защиты сайтов.
>
> Пользователь самостоятельно задаёт URL сервиса, вводит собственные учётные данные локально и несёт полную ответственность за соблюдение пользовательского соглашения, лицензионного договора и правил конкретного веб-сервиса.
>
> **Не используйте** автоматизированный поиск и выгрузку документов для передачи в ИИ/LLM на коммерческих сервисах, если пользовательское соглашение или договор с правообладателем запрещает такую обработку без письменного согласия. Применяйте инструмент только к открытым источникам, собственным корпоративным базам либо к сервисам, на работу с которыми у вас есть прямое разрешение.

---

## Возможности

- **Локальное хранение секретов**: адрес сервиса и логин/пароль хранятся только на вашей машине в `.env` (права `600`) и никогда не передаются в репозиторий или облако.
- **Полный текст без UI-мусора**: при выгрузке в `markdown` или `pdf` сначала выполняется штатный экспорт документа в DOCX, из которого извлекается чистый текст в исходном порядке блоков и таблиц.
- **Поиск по категориям**: нормативные акты (`regulation`), судебная практика (`court_decision`), статьи и комментарии (`article`), общий поиск (`both`).
- **Каталог и дедупликация (SQLite)**: составной ключ `(source_url, output_format)` позволяет хранить один документ в разных форматах без перезаписи и проверяет наличие файла на диске перед возвратом дубликата.
- **Безопасные имена файлов**: корректная обработка точек в датах/инициалах, лимит длины имени по UTF-8 байтам (ext4/macOS/Windows) и защита от зарезервированных имён Windows.
- **Кроссплатформенность**: macOS, Linux, Windows / WSL.

---

## Сценарий 1. Установка для Hermes Agent

### Вариант А — через репозиторий

```bash
git clone https://github.com/KunDeal/connect-legal-SPS.git ~/.hermes/skills/connect-legal-browser-service
python3 ~/.hermes/skills/connect-legal-browser-service/scripts/install_connectors.py \
  --hermes-home ~/.hermes
```

На Linux/WSL для работы Chromium могут потребоваться системные библиотеки — установщик проверит их автоматически и при необходимости подскажет точную команду:

```bash
sudo ~/.hermes/plugins/legal-docs/.venv/bin/python -m playwright install-deps chromium
```

### Вариант Б — через чат с Hermes

Передайте агенту папку или ZIP-архив скилла и попросите:
`«Установи connect-legal-browser-service»` — агент выполнит установку по инструкции из `SKILL.md`, после чего предложит безопасно подключить локальный `.env`.

### Настройка `.env`

Скопируйте пример и заполните локально (не отправляйте пароль в чат):

```bash
cp ~/.hermes/plugins/legal-docs/.env.example ~/.hermes/plugins/legal-docs/.env
chmod 600 ~/.hermes/plugins/legal-docs/.env
```

Обязательные переменные:
- `LEGAL_DOCS_LOGIN_URL` — полный HTTPS-адрес страницы входа вашего сервиса;
- `LEGAL_DOCS_LOGIN` / `LEGAL_DOCS_PASSWORD` — ваши локальные учётные данные.

Опциональные переменные (см. `.env.example`):
- `LEGAL_DOCS_SECONDARY_LOGIN` / `LEGAL_DOCS_SECONDARY_PASSWORD` — второй аккаунт для автоматического fallback при `account_in_use`;
- `LEGAL_DOCS_MAX_SEARCH_CANDIDATES` — лимит кандидатов в поиске (1–30, по умолчанию 30);
- `LEGAL_DOCS_MAX_DOCUMENTS` — лимит выгрузки в `collect` за один запуск (1–10, по умолчанию 10; больше 10 скачиваются последовательными батчами);
- `LEGAL_DOCS_SEARCH_TIMEOUT_SECONDS` — таймаут ожидания серверного поиска (15–180 с, по умолчанию 75).

После этого перезапустите Hermes — появятся инструменты плагина (`docsearch_check`, `docsearch_start_search`, `docsearch_start_collection`, `docsearch_job_status`).

---

## Сценарий 2. Автономный CLI для Claude Code, Codex CLI, OpenCode и терминала

Ядро плагина не зависит от Hermes Agent. Любой агент с доступом к bash/терминалу может работать через `scripts/legal_docs_cli.py`, который возвращает структурированный JSON.

### 1. Развёртывание окружения

```bash
git clone https://github.com/KunDeal/connect-legal-SPS.git
cd connect-legal-SPS/assets/plugins/legal-docs

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
# На Linux/WSL при необходимости:
# sudo .venv/bin/python -m playwright install-deps chromium
```

### 2. Локальная конфигурация

```bash
cp .env.example .env
chmod 600 .env
# Заполните LEGAL_DOCS_LOGIN_URL, LEGAL_DOCS_LOGIN, LEGAL_DOCS_PASSWORD
```

### 3. Основные команды CLI

Все команды запускаются строго по одной (при параллельном запуске возвращается `busy`):

```bash
# Проверка готовности окружения
.venv/bin/python scripts/legal_docs_cli.py check

# Проверка входа и сохранение браузерной сессии
.venv/bin/python scripts/legal_docs_cli.py connect

# Поиск кандидатов (regulation | court_decision | article | both; limit 1–30)
.venv/bin/python scripts/legal_docs_cli.py search \
  --query "ст 395 ГК РФ" \
  --kind regulation \
  --limit 10

# Ожидание завершения задачи (search или collect)
.venv/bin/python scripts/legal_docs_cli.py status --job-id <JOB_ID> --wait 120

# Выгрузка выбранных кандидатов (docx | markdown | pdf)
.venv/bin/python scripts/legal_docs_cli.py collect \
  --search-id <SEARCH_ID> \
  --candidate-ids <CANDIDATE_ID_1,CANDIDATE_ID_2> \
  --format markdown
```

Для **Codex CLI** и **Claude Code** можно также подключить корневую папку репозитория как скилл (`SKILL.md` + `agents/openai.yaml`), чтобы агент знал правила работы с CLI и форматом ответов.

---

## Тестирование

```bash
# Тесты плагина (36 тестов)
cd assets/plugins/legal-docs
python3 -m unittest discover -s tests -p "test_*.py"

# Тесты установщика (17 тестов) и самопроверка
cd ../../..
python3 -m unittest discover -s scripts/tests -p "test_*.py"
python3 scripts/install_connectors.py --self-test
```

---

## Структура репозитория

- `SKILL.md` — инструкция скилла для ИИ-агентов.
- `agents/openai.yaml` — метаданные скилла в формате OpenAI/Codex.
- `scripts/` — установщик (`install_connectors.py`), импорт реквизитов, упаковщик (`package_skill.py`) и тесты.
- `assets/plugins/legal-docs/` — сам плагин (`legal_docs_plugin/`, `tools.py`, `plugin.yaml`, `scripts/legal_docs_cli.py`, `tests/`).
- `THIRD-PARTY-NOTICES.md` — уведомления о сторонних зависимостях (Playwright, `python-docx`).

---

## Лицензия

MIT — см. [LICENSE](LICENSE).
