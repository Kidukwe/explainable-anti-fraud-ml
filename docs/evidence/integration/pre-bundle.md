# MLAF-8: проверка HTTP-границы без bundle

Историческая запись этапа от 03.12.2026. Текущее поведение CatBoost и результаты
пяти контрольных запросов описаны в [инструкции MLAF-8](../../mlaf-8-integration.md).

Дата: 03.12.2026. Исполнитель: Codex; не независимая приёмка команды.
Ветка: `feature/MLAF-8-inference-integration`, рабочие изменения без нового коммита.

Проверки выполнены в локальном Python 3.12.13 окружении проекта.
Команды используют существующее `.venv` без синхронизации зависимостей.
Кеш uv вынесен во временную папку из-за ограничений доступа к домашнему кешу.

```text
UV_CACHE_DIR=/private/tmp/mlaf8-uv-cache uv run --frozen --no-sync ruff check .
All checks passed!

UV_CACHE_DIR=/private/tmp/mlaf8-uv-cache uv run --frozen --no-sync ruff format --check .
51 files already formatted

UV_CACHE_DIR=/private/tmp/mlaf8-uv-cache uv run --frozen --no-sync pytest
tests/test_inference_boundary.py: 24 passed
tests/test_operations.py: 6 passed
tests/test_schemas.py: 21 passed
51 passed
```

Тесты через FastAPI TestClient подтверждают:

- 422 для отсутствующего, пустого, пробельного, числового/null ID и лишних полей;
- 422 для синтаксически неверного JSON без отражения исходного body;
- 503 `model_unavailable` без score и с новым request_id для каждого запроса;
- 503 `dataset_unavailable`, если snapshot не настроен, повреждён или недопустим;
- 200 с пустым `items` только для действительно доступного пустого snapshot;
- успешные страницы списка, сохранение порядка и границ страницы;
- ограничения limit/offset и предельного размера файла;
- отклонение повторных ID, пустой версии и лишнего поля target;
- загрузку snapshot один раз на startup, чтение из памяти после изменения/удаления
  исходного файла и загрузку новой версии после следующего startup;
- readiness 503 даже при доступных операциях;
- безопасный 500 без пути и исходного сообщения исключения;
- совпадение ID в теле ошибки и заголовке X-Request-ID;
- ошибки в OpenAPI описаны схемой ErrorResponse.

Все данные в тестах синтетические и создаются только во временных файлах pytest.
Ни model score, ни реальная первая цепочка не проверялись. Браузерный UI,
нагрузочные сценарии, Docker, CI и независимое review здесь не проверялись.
Docker-конфигурация и frontend не изменены.

## Остаток до приёмки

Нужны согласованный versioned bundle, разрешённые данные и формат ML-входов.
Не выполнены реальный score, 404 поиска операции, проверка несовместимого bundle,
offline/API/UI parity и независимая проверка Ксюши. Эта запись не является
основанием считать MLAF-8 завершённой.
