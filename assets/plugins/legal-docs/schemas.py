"""Hermes tool schemas for the LegalDocs plugin."""

DOCSEARCH_CHECK = {
    "name": "docsearch_check",
    "description": (
        "Проверить готовность локального плагина справочно-правовой системы: зависимости, "
        "учётные данные, адрес входа и режим браузера. Не раскрывает секреты."
    ),
    "parameters": {"type": "object", "properties": {}},
}

DOCSEARCH_START_CONNECTION = {
    "name": "docsearch_start_connection",
    "description": (
        "Проверить вход и доступность поисковой поверхности справочно-правовой системы без поиска и выгрузки."
    ),
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}

DOCSEARCH_START_SEARCH = {
    "name": "docsearch_start_search",
    "description": (
        "Запустить авторизованный поиск в онлайн-версии справочно-правовой системы через штатный UI. "
        "Возвращает job_id; затем опрашивай docsearch_job_status. Ищет НПА, судебные акты "
        "или авторские статьи и комментарии."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Краткий поисковый запрос на русском языке, до 500 символов",
            },
            "document_kind": {
                "type": "string",
                "enum": ["regulation", "court_decision", "article", "both"],
                "description": (
                    "regulation = НПА, court_decision = судебные акты, "
                    "article = авторские статьи и комментарии, both = НПА и судебные акты"
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "description": "Максимум кандидатов (1–30), обычно 5–10; для широких или шумных запросов 15–30",
            },
        },
        "required": ["query", "document_kind", "limit"],
    },
}

DOCSEARCH_START_COLLECTION = {
    "name": "docsearch_start_collection",
    "description": (
        "Скачать выбранные результаты сохранённого поиска справочно-правовой системы штатной кнопкой "
        "экспорта; при отсутствии нужного экспорта создать выбранный DOCX, PDF или Markdown "
        "из видимого текста. Возвращает job_id."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "search_id": {
                "type": "string",
                "description": "search_id из завершённого docsearch_start_search",
            },
            "candidate_ids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 10,
                "description": "Только релевантные candidate_id из результата поиска",
            },
            "output_format": {
                "type": "string",
                "enum": ["docx", "pdf", "markdown"],
                "description": "Формат, который пользователь выбрал до начала выгрузки",
            },
        },
        "required": ["search_id", "candidate_ids", "output_format"],
        "additionalProperties": False,
    },
}

DOCSEARCH_JOB_STATUS = {
    "name": "docsearch_job_status",
    "description": (
        "Проверить состояние фонового поиска или сбора документов справочно-правовой системы. "
        "При активной работе long-poll занимает до 5 секунд; при успехе возвращает "
        "кандидатов либо пути к папке, manifest.json и ZIP."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "job_id ранее запущенной операции"}
        },
        "required": ["job_id"],
    },
}
