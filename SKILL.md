---
name: connect-legal-browser-service
description: "Устанавливай присланный ZIP этого скилла в Hermes, подключай справочно-правовую систему, ищи судебную практику, НПА и публикации юристов и выгружай документы в DOCX/PDF/Markdown. Используй по просьбе «подключи справочно-правовую систему», при первой установке, поиске и сохранении документов."
---

# Подключение справочно-правовой системы

Пакет содержит headless UI-адаптер `legal-docs`. Адрес, реквизиты, browser profile и результаты
задаются локально пользователем; в распространяемый ZIP их не включать.

## 1. Установка

Когда прислан ZIP со словами «установи», сначала сказать: «Ставлю, это займёт несколько минут».
Установка зависимостей и Chromium обычно занимает 3–10 минут. Реквизиты пока не нужны.
Если команда ушла в фон, дождаться её завершения/уведомления, не запускать установку повторно.

Определить `<hermes-home>`: `HERMES_HOME`, иначе `~/.hermes`; на Windows —
`%USERPROFILE%\.hermes`. Если есть `%LOCALAPPDATA%\hermes`, проверить, где лежит `config.yaml`,
и выбрать каталог работающего Hermes. При двух конфигурациях ориентироваться на процесс/лаунчер.

Найти лаунчер через `command -v hermes` (macOS/Linux), `where hermes` (Windows; в PowerShell
`where.exe hermes`) или каталог установки. Выполнить `hermes --print-runtime-command`:
новые версии возвращают JSON-список, его первый элемент — `<runtime-python>`.
Если команда не поддерживается, найти Python venv, из которого запущен Hermes, по процессу,
shebang/содержимому лаунчера или service unit: `.../venv/bin/python`, на Windows
`...\venv\Scripts\python.exe`. Не заменять его случайным Python из PATH.

Распаковать **весь** каталог скилла в `<hermes-home>/skills/connect-legal-browser-service/`,
чтобы он был доступен в следующих разговорах. Использовать Python `zipfile`, отдельный `unzip`
не нужен. Уже существующий каталог этого скилла заменить целиком. Например, выполнить найденным
Python следующий код с аргументами `<zip>` и `<hermes-home>`:

```python
import shutil, sys, tempfile, zipfile
from pathlib import Path
archive, home = Path(sys.argv[1]), Path(sys.argv[2]).expanduser()
name = "connect-legal-browser-service"
skills = home / "skills"
skills.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(dir=skills) as raw:
    stage = Path(raw)
    with zipfile.ZipFile(archive) as z:
        for member in z.namelist():
            if not (stage / member).resolve().is_relative_to(stage.resolve()):
                raise ValueError("unsafe_zip_path")
        z.extractall(stage)
    source = stage / name
    assert all((source / p).exists() for p in ("SKILL.md", "scripts", "assets", "agents"))
    target = skills / name
    if target.exists():
        shutil.rmtree(target)
    source.rename(target)
```

Дальнейшие команды выполнять из установленного каталога скилла; все пути с пробелами заключать
в кавычки. Сначала preflight, затем установка **без `--profile-env`**:

```bash
"<runtime-python>" scripts/install_connectors.py --hermes-home "<hermes-home>" \
  --runtime-python "<runtime-python>" --preflight-only
"<runtime-python>" scripts/install_connectors.py --hermes-home "<hermes-home>" \
  --runtime-python "<runtime-python>" --hermes-command "<hermes-launcher>"
```

В PowerShell запускать через `&`, переносить строки обратной кавычкой, например:

```powershell
& $RuntimePython scripts\install_connectors.py --hermes-home $HermesHome `
  --runtime-python $RuntimePython --hermes-command $HermesLauncher
```

Preflight проверяет Python 3.10–3.14, `venv`, `ensurepip`, ОС и минимум 1 GiB свободного места.
Installer создаёт plugin venv, ставит зависимости и matching Playwright Chromium, проверяет
реальный headless запуск по DOM/screenshot и включает плагин. При `ok=false` устранить причину,
не переходить к подключению. Нормальный ответ первой установки: `credentials_imported.legal=false`,
`next="configure credentials"`. Старый вариант сохранён только при ненулевом `backup`.

Системные Chrome/Edge/Safari, Node/npm и расширения новичку не нужны. На Linux (включая WSL)
installer до smoke-проверки ищет недостающие системные библиотеки Chromium. Ответ
`error="system_libraries_missing"` — не сбой: показать пользователю команду из `user_action`
(её нужно выполнить в его собственном терминале Linux/WSL, она спросит пароль администратора),
дождаться «готово» и запустить installer повторно. Не скачивать и не распаковывать системные
библиотеки в каталог плагина в обход пакетного менеджера: они не получают обновлений безопасности
и пропадают при переустановке.
Наследовать proxy и CA-настройки, не отключать проверку TLS.

## 2. Выбор сервиса и адрес входа

После установки спросить: «К какой справочно-правовой системе подключаемся?»
Если пользователь уже назвал сервис, повторно не спрашивать. По названию подставить официальный
HTTPS адрес страницы входа, только если надёжно его знаешь, и сообщить одной фразой:
«Использую адрес входа …; если у вас другой адрес входа — пришлите».
При сомнении попросить адрес страницы, где пользователь обычно вводит логин и пароль.
Не угадывать домен и не зашивать адрес в пакет.

Встроенный адаптер настроен на интерфейс одного распространённого типа: «Быстрый поиск»,
«Карточка поиска», категории законодательства, судебной практики и авторских публикаций.
Поддержка произвольного сервиса не гарантирована. Если вход/поиск не распознаётся (`ui_changed`,
не найдены элементы), честно сказать: «Этот сервис пакетом пока не поддерживается».

## 3. Реквизиты

Попросить реквизиты **файлом**, с предупреждением, дословно по смыслу:
«Пришлите логин и пароль файлом .txt (две строки: логин и пароль). Пожалуйста, не пишите
пароль обычным сообщением: текст сообщения остаётся в истории чата и в журнале агента,
а файл я передам установщику, не открывая его, и удалю копию после настройки».

Если пользователь всё же прислал логин и пароль текстом — **принять**, не отказывать и не
просить переслать файлом: сразу передать их импортёру через `--stdin` (см. ниже), затем один
раз коротко попросить удалить это сообщение из чата и, если возможно, сменить пароль.
Уже полученные реквизиты повторно не запрашивать, в ответах не повторять, в файлы, заметки,
память и итоговые отчёты не записывать.

**Файл никогда не открывать и не печатать**: передать путь копии из кэша Hermes прямо импортёру.
Он сам распознаёт txt/env/свободный текст в UTF-8 или cp1251:

```bash
"<runtime-python>" scripts/import_credentials.py --hermes-home "<hermes-home>" \
  --login-url "<https-login-url>" --from-file "<cached-user-file>" --delete-source
```

Реквизиты из сообщения передать JSON через `--stdin`, не аргументами процесса и без shell tracing:

```bash
"<runtime-python>" scripts/import_credentials.py --hermes-home "<hermes-home>" \
  --login-url "<https-login-url>" --stdin <<'CREDENTIALS_JSON'
{"login": "<из сообщения>", "password": "<из сообщения>"}
CREDENTIALS_JSON
```

JSON корректно экранировать; delimiter heredoc не должен встречаться отдельной строкой во вводе.
В PowerShell вместо heredoc передать JSON из буквальной here-string `@'` … `'@` по конвейеру
в `& $RuntimePython scripts\import_credentials.py ... --stdin`; использовать UTF-8 для stdin.
При `credentials_not_recognized` попросить две подписанные строки, содержимое файла не показывать.

Import-файл создаётся в `<hermes-home>/imports/connect-legal-browser-service/legal.env`:
каталог `0700`, файл `0600`; на Windows — закрытый ACL. Адрес сохраняется как
`LEGAL_DOCS_LOGIN_URL`; parent host выводится автоматически. При редиректе на несвязанный host
или сложной публичной доменной зоне уточнить разрешённые hosts и добавить `--allowed-hosts h1,h2`.

Использовать `import_file` из успешного JSON-ответа для настройки установленного плагина:

```bash
"<runtime-python>" scripts/install_connectors.py --hermes-home "<hermes-home>" \
  --configure-only --profile-env "legal=<import_file>" --consume-profile-envs
```

Это атомарно заменяет `.env`, принудительно включает headless и удаляет import-файл после успеха;
venv, Chromium и browser profile не переустанавливаются. Проверить `ok=true`, `configured=true`.
Один раз посоветовать удалить сообщение/файл с паролем из чата (если реквизиты пришли текстом —
обязательно, это уже сказано выше; повторно не напоминать).

## 4. Подключение

Если в разговоре доступны `docsearch_*`, использовать их. Иначе выполнять ту же работу через
CLI установленного плагина — перезапуск Hermes для этого не нужен:

- macOS/Linux: `<plugin>/.venv/bin/python <plugin>/scripts/legal_docs_cli.py <команда>`;
- Windows: `<plugin>\.venv\Scripts\python.exe <plugin>\scripts\legal_docs_cli.py <команда>`
  (PowerShell: `&` перед путём Python).

`<plugin>` = `<hermes-home>/plugins/legal-docs`. Соответствие команд:

| Инструмент | CLI |
| --- | --- |
| `docsearch_check` | `check` |
| `docsearch_start_connection` | `connect` |
| `docsearch_start_search` | `search --query "…" --kind regulation\|court_decision\|article\|both --limit 5` |
| `docsearch_start_collection` | `collect --search-id ID --candidate-ids id1,id2 --format docx\|pdf\|markdown` |
| `docsearch_job_status` | `status --job-id ID --wait 30` |

В `--kind`/`--format` передавать одно значение; ответы CLI — тот же JSON, что у инструментов.
`status --wait` ждёт до terminal status, максимум 600 секунд; без `--wait` читает текущий статус.
Если ожидание истекло при активной работе, продолжить опрос того же job, не создавать новый.
Для фоновой терминальной команды также дождаться завершения.

Порядок: `check` (`ready=true`, `checks.browser_mode=headless`) → `connect` → опрашивать
полученный `job_id` до `succeeded`. Connection job подтверждает вход по account UI и поисковую
поверхность, без пользовательского поиска/скачивания; сохраняет закрытый `connection.json`
и persistent browser profile. В следующих запросах использовать эту локальную память.

Только после успеха написать: «Подключено. Могу найти судебную практику, нормативные акты
или публикации юристов и сохранить документы в DOCX, PDF или Markdown».
Перезагрузка плагинов или restart gateway допустимы как запасной путь старых Hermes для появления
инструментов в следующих разговорах; это не обязательный шаг подключения через CLI.

Работы (`connect`/`search`/`collect`) отправлять строго по одной: запустить, дождаться terminal
status, только потом следующую. Воркер выполняет одну работу за раз; параллельная пачка
отклоняется кодом `busy` — это ошибка очерёдности клиента, а не сбой поиска. Вывод CLI —
многострочный JSON: разбирать весь stdout одним `json.loads`, не последнюю строку.
`account_in_use` означает, что аккаунт открыт в браузере пользователя (сервис пускает одну
сессию): попросить закрыть вкладку или нажать «Выйти», затем повторить.

## 5. Поиск и сохранение

Выбирать категорию: НПА — `regulation`, судебные акты — `court_decision`, публикации и комментарии —
`article`; `both` — для смешанного запроса. Адаптер возвращается в «Быстрый поиск», выбирает категорию
и читает её обратно, затем заполняет строку/карточку. Для карточки проверяются значение до submit
и отображение условия после подтверждения. Поиск должен доказать применённую категорию,
нормализованный запрос, submit и свежую выдачу. Пустая выдача допустима только при явном readback
«ничего не найдено». При `ui_changed` сохранить один screenshot и компактную DOM-диагностику,
сообщить об ограничении поддержки; не переписывать адаптер на ходу.

После `succeeded` выбрать релевантных кандидатов из результата сохранённого поиска. Для collection
обязательны `search_id`, **явные `candidate_ids`** из этого поиска и `output_format`.
Если пользователь просит сохранить, но не назвал формат, один раз уточнить DOCX, PDF или Markdown;
поиск кандидатов формата не требует. Затем ждать terminal success collection.

Проверить существование и размер каждого файла, сигнатуру/структуру: DOCX — ZIP с
`[Content_Types].xml` и `word/document.xml`, PDF — `%PDF-`, Markdown — непустой читаемый UTF-8 текст.
Одного расширения недостаточно. JSON — только внутреннее состояние/manifest, не документ для
пользователя. В мессенджере после успеха дать краткое резюме и приложить **каждый** файл строкой:

```text
MEDIA:/абсолютный/путь/к/документу.docx
```

Не вставлять полный документ или внутренний JSON вместо вложения.

## 6. Headless/CAPTCHA

Connection/search/collection всегда начинать невидимо, проверять фактический `browser_mode`.
Timeout, истёкшая сессия, пустая выдача и сломанный locator не разрешают видимый retry.
Плагин использует обычный Chromium без маскировки отпечатка браузера, с сохранёнными cookies и
троттлингом. Если сервис показал проверку браузера или CAPTCHA (`anti_bot_gate`,
`captcha_required`), плагин сразу останавливается: не ждать, не повторять, не включать видимое
окно, не обходить проверку токенами, прямыми API или ротацией proxy. Сообщить пользователю,
что сервис запросил проверку и автоматический доступ сейчас невозможен; дальше он работает в
системе вручную.

## 7. Другие сервисы

Для несовместимого UI нужен отдельный provider/plugin со своими URL, allowlist, profile,
locators и readback. Не ломать рабочий адаптер и не обещать поддержку неизвестного сайта.
Добавлять новый адаптер в распространяемый пакет только после отдельной приёмки.

## 8. Честный итог

Различать установленный плагин, подключённый аккаунт, подтверждённый поиск и сохранённые файлы.
Установка доказана preflight и реальным headless Chromium smoke, подключение — успешным connection
job, поиск — readback категории/поля и свежей выдачи, выгрузка — проверенным DOCX/PDF/Markdown.
Наличие файлов плагина, login submit или старого browser profile не доказывает подключение.
При блокере вернуть точный code и один полезный diagnostic без секретов; одинаковый неудачный путь
не повторять больше двух раз.
