# MLAF-8: запуск и проверка backend с CatBoost

Backend при старте загружает snapshot выбранных операций, полный CSV истории
и совместимый CatBoost-бандл MLAF-24.

Для оценки выбранного ID вызывается `score_operation(history, operation_id)`.
Метод рассчитывает исторические признаки на время операции и возвращает score.
Порог и версии берутся из загруженного бандла. Загрузка и вычисления вынесены
в `run_in_threadpool`.

25.12.2026 пять контрольных операций локального бандла проверены через HTTP API.
Все score совпали с verification.json, абсолютная разница равна нулю.
Результаты и команды повторной проверки приведены ниже.

## Что реализовано

| Запрос | Фактическое поведение |
| --- | --- |
| `GET /healthz` | 200, если процесс API работает |
| `GET /readyz` | 200 при загруженных snapshot и совместимом бандле, иначе 503 |
| `GET /api/v1/operations` | 200 со страницей операций или пустым списком |
| `GET /api/v1/operations` без доступного snapshot | 503 `dataset_unavailable` |
| `POST /api/v1/predict` для известной операции с загруженной моделью | 200 со score, порогом и версиями |
| `POST /api/v1/predict` для неизвестного ID при загруженном snapshot | 404 `operation_not_found` |
| `POST /api/v1/predict` с неверным телом | 422 `validation_error` |
| `POST /api/v1/predict` без доступной модели | 503 `model_unavailable` |
| `POST /api/v1/predict` с повреждённым или несовместимым бандлом | 503 `model_incompatible` |
| Непредвиденная ошибка приложения | 500 `internal_error` |

## Файлы и ответственность

- `backend/app.py`: фабрика приложения, startup/shutdown, маршруты и OpenAPI.
- `backend/errors.py`: идентификатор запроса, безопасные 422/500/503.
- `backend/operations.py`: ограниченный кеш snapshot и выдача страниц.
- `src/antifraud/models/historical_catboost_bundle.py`: загрузка модели и оценка операции.
- `scripts/build_verification_snapshot.py`: выбор контрольных ID из CSV и сборка snapshot.
- `tests/test_inference_boundary.py`: HTTP-контракты, жизненный цикл кеша и CatBoost.
- `tests/conftest.py`: маленький CatBoost-бандл для независимых тестов модели и API.

`create_app()` создаёт независимый экземпляр приложения. Это позволяет проверять
разные источники данных без глобального изменяемого кеша между тестами.

## Источник операций

Для запуска нужны три пути, заданные в окружении процесса:

| Переменная | Назначение |
| --- | --- |
| `OPERATIONS_SNAPSHOT_PATH` | JSON со списком выбранных операций |
| `HISTORY_CSV_PATH` | Полный CSV FDH для расчёта исторических признаков |
| `CATBOOST_BUNDLE_PATH` | Папка с model.cbm, feature_schema.json и manifest.json |

Snapshot использует оболочку OperationsResponse с dataset_version и items.
Каждая запись содержит operation_id, event_time, amount, customer_id и terminal_id.
Типы и ограничения проверяются схемой. ID должны быть уникальны после удаления
пробелов по краям. Лишние поля, включая target, запрещены.

Для контрольной проверки скрипт build_verification_snapshot.py берёт ID из
verification.json, сверяет SHA-256 исходного CSV с manifest.json и выбирает
соответствующие строки. Полный CSV хранится отдельно от JSON-snapshot.
Backend проверяет совпадение версии данных у CSV, snapshot и бандла.

Snapshot заранее определяет набор доступных операций. Правила авторизации
пользователей пока требуют отдельного согласования.

Ограничения JSON-snapshot и страниц списка:

- размер файла до 16 MiB, не более 100 000 записей;
- limit по умолчанию 100, допустимый диапазон от 1 до 1000;
- offset по умолчанию 0, целое неотрицательное число;
- порядок соответствует порядку записей в snapshot;
- страница за концом списка возвращает пустой items;
- неверный limit или offset получает 422.

Эти ограничения относятся к JSON-snapshot. Полный CSV с 1 754 155 строками
загружается для вычисления исторических признаков. В этой проверке список
операций формируется из пяти контролей бандла. Формирование дневного top-1%
относится к отдельному режиму MLAF-1.

CSV, snapshot и бандлы хранятся в artifacts/ вне Git. Файлы должны находиться
вне backend/static. Переменные задаются процессу явно, установка значений
в .env сама по себе их uvicorn не передаёт. Монтирование артефактов и установка
ML extra в Docker требуют отдельной настройки контейнерного запуска.

## Асинхронность и кеширование

При старте lifespan загружает snapshot, полный CSV и CatBoost через
run_in_threadpool. Каждый worker хранит собственные данные и модель в памяти.
Повторные HTTP-запросы используют загруженные объекты.

Snapshot и история считаются неизменяемыми до перезапуска процесса.
При обновлении данных нужно подготовить versioned CSV, snapshot и совместимый
бандл, затем перезапустить все worker-процессы с одной версией артефактов.
При завершении процесса ссылки на данные и модель освобождаются.

Для оценки вызывается score_operation с полной историей и ID выбранной операции.
Вызов выполняется через run_in_threadpool. Исторический pipeline учитывает
события строго до event_time, а метки использует после задержки 7 суток.
Число параллельных вызовов отдельно в приложении пока не настроено.
Результаты score по ID отдельно не кешируются.

API устанавливает Cache-Control: no-store. Каждый запрос получает новый
X-Request-ID, который совпадает с request_id в теле ошибки. Входной
X-Request-ID клиента не принимается как доверенный идентификатор.

Ошибки не возвращают исходные значения ввода, пути и traceback. В details допускаются
имена известных полей `operation_id`, `limit`, `offset`; неизвестные ключи body
обозначаются как `body`, чтобы не отражать произвольные пользовательские строки.

| Ошибка поля | Публичный code |
| --- | --- |
| Отсутствующее поле | `required` |
| Неверный тип строки | `invalid_type` |
| Пустая строка | `empty` |
| Лишнее поле | `extra_forbidden` |
| Синтаксически неверный JSON | `invalid_json` |
| Прочее нарушение ограничения | `invalid_value` |

## Проверка без настроенных артефактов

Остановить ранее запущенный сервер через Ctrl+C. Из корня репозитория запустить
отдельный сервер без переменных артефактов:

```bash
env -u HISTORY_CSV_PATH -u CATBOOST_BUNDLE_PATH -u OPERATIONS_SNAPSHOT_PATH \
  uv run --frozen --extra ml uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

Во втором терминале:

```bash
curl -i http://127.0.0.1:8000/api/v1/operations
curl -i -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8000/api/v1/predict
curl -i -H 'Content-Type: application/json' -d '{"operation_id":"456"}' http://127.0.0.1:8000/api/v1/predict
```

Ожидаются 503 dataset_unavailable, 422 validation_error и 503 dataset_unavailable.
Для проверки с моделью остановить этот сервер и запустить следующий сценарий.

## Локальный запуск backend с CatBoost

Команды выполняются из корня репозитория. При отсутствии CSV и бандла
сначала выполнить генерацию по [MLAF-12](data/acquisition.md#полная-конфигурация)
и сборку по [MLAF-24](research/historical-features-report.md#воспроизведение).
После генерации проверить SHA-256 CSV по docs/data/data-manifest-full.json.
Пути в примерах соответствуют локальному проверенному запуску.

```bash
uv sync --frozen --extra ml

export HISTORY_CSV_PATH="artifacts/mlaf-12-full-2026-12-05/run-1.csv"
export CATBOOST_BUNDLE_PATH="artifacts/mlaf-24-catboost-v1"
export OPERATIONS_SNAPSHOT_PATH="artifacts/mlaf-24-verification-snapshot.json"
```

Если snapshot ещё не создан, собрать его:

```bash
uv run --frozen --extra ml python scripts/build_verification_snapshot.py \
  --csv "$HISTORY_CSV_PATH" \
  --bundle "$CATBOOST_BUNDLE_PATH" \
  --output "$OPERATIONS_SNAPSHOT_PATH"
```

Выходной файл должен быть новым. При ошибке сборки остановиться и проверить
хеши, наличие контрольных ID и путь к выходному файлу. Готовый snapshot
повторно собирать в тот же файл не требуется.

В том же терминале запустить сервер:

```bash
uv run --frozen --extra ml uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

Дождаться Application startup complete. Команды проверки выполнять во втором
терминале из корня репозитория. После замены артефактов сервер перезапускается.

## Проверка backend

```bash
curl -i http://127.0.0.1:8000/readyz
curl -i http://127.0.0.1:8000/api/v1/operations
```

Оба запроса должны вернуть 200. Ответ readiness имеет вид {"status":"ready"},
а список содержит пять ID из verification.json.

Автоматическая сверка пяти операций выполняется во втором терминале:

```bash
uv run --frozen --extra ml python scripts/verify_inference.py \
  --bundle artifacts/mlaf-24-catboost-v1
```

Дополнительно проверить неизвестный ID и неверное тело запроса:

```bash
curl -i -H 'Content-Type: application/json' -d '{"operation_id":"unknown-id"}' http://127.0.0.1:8000/api/v1/predict
curl -i -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8000/api/v1/predict
```

Ожидаются 404 operation_not_found и 422 validation_error.
При недоступной модели ожидается 503 model_unavailable, а при выявленной
загрузчиком несовместимости — 503 model_incompatible. HTTP-ответ сохраняет
score при недоступном XAI с явными shap/llm unavailable и checks not_run.

## Фактический результат 25.12.2026

Алина выполнила локальный HTTP-прогон пяти контрольных операций.
Проверены статус 200, версии, порог и правило score >= threshold.

- model_version — catboost-hist-c-v1-1fae984dc282.
- feature_schema_version — fdh-historical-v1, конфигурация C.
- dataset_version — 4f04feb3195e896df50f5047020dfbc54592345ed3bf4f064f2e9d6ca2e6153e.
- threshold — 0.3317127681255883.
- score_absolute_tolerance — 1e-12.

| operation_id | Score API, отображение до 15 знаков | Абсолютная разница с контролем |
| --- | ---: | ---: |
| 1005402 | 0.000702382631859 | 0 |
| 1024869 | 0.331712768125588 | 0 |
| 1078008 | 0.999949175479608 | 0 |
| 941258 | 0.003256785483872 | 0 |
| 1013220 | 0.988613044629783 | 0 |

Операция 1024869 проверяет границу score == threshold.
Решение для неё равно true, как в expected_decision.
Равенство и разница проверялись до округления вывода.

После исправлений независимого review локально прошли 117 тестов
в окружении с ML extra, Ruff, форматирование и git diff --check.
В тестах используется маленький бандл из tests/conftest.py и временные файлы.

В отдельном базовом окружении без ML extra прошли 73 теста и 39 пропусков
ML-проверок. В CI job quality проверяет базовое окружение, а job ml-integration
устанавливает ML extra и выполняет все 117 тестов, включая загрузку CatBoost
и HTTP-инференс. Оба режима используют зафиксированные зависимости uv.lock.

```bash
uv run --frozen --extra ml ruff check .
uv run --frozen --extra ml ruff format --check .
uv run --frozen --extra ml pytest
git diff --check
```

Контрольный HTTP-прогон подтверждает передачу score через backend.
Нагрузочное тестирование и независимое review команды ещё предстоят.

## До приёмки backend

Подготовить PR из ветки MLAF-8, приложить команды и результаты контрольного
HTTP-прогона и получить независимое review. Обязательные CI-проверки должны
пройти на итоговом коммите. Завершение всей MLAF-8 также требует отдельной
совместной проверки цепочки API → UI.


## Защита по результатам независимого review

До readiness проверяется весь CSV: обязательные столбцы, уникальные числовые ID,
даты до секунды без timezone, конечные неотрицательные суммы и бинарный TX_FRAUD.
Все пять полей каждой операции snapshot должны точно совпадать с CSV.
Несоответствие закрывает доступ к этому snapshot и даёт 503 dataset_unavailable.
Пока используется полный offline CSV с метками: отсутствие TX_FRAUD не поддерживается,
но отклоняется при старте вместо 500 при оценке. Поддержку отдельных немаркированных
операций и оптимизацию повторной проверки истории нужно согласовать с MLAF-24.

Readiness возвращает текущую причину: dataset_unavailable, model_unavailable или
model_incompatible. Отсутствие ML extra и повреждение CatBoost не отключают healthz.
Версии бандла должны быть непустыми строками; задержка меток manifest и схемы
должна равняться семи дням, как в согласованной конфигурации MLAF-24.
Это защитная проверка API, а не изменение алгоритма признаков или ML-бандла.

Сумма в snapshot принимается только как JSON-число: boolean и строки запрещены.
Некорректная UTF-8 кодировка даёт HTTP 400 в ErrorResponse с request_id.
Ошибки логируются с request_id, кодом и статусом, неожиданные исключения — также
с типом исключения. На INFO пишется завершение запроса; тела и записи CSV не логируются.

CLI проверки и сборки snapshot требуют ровно пять уникальных контрольных ID.
Пустой или повторяющийся набор отклоняется до HTTP-запросов.


После правок повторно загружены настоящий CSV на 1 754 155 строк и локальный
бандл catboost-hist-c-v1-1fae984dc282: readiness 200, все пять контрольных
операций совпали с verification.json с абсолютной разницей score 0.
