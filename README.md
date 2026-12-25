# Explainable Anti-Fraud ML

Учебный командный проект университетского практикума по заданию партнёра OZON.
Это не официальный продукт OZON и не заявление об одобрении компанией.

Цель — поддержка антифрод-аналитика: оценка подозрительных операций, объяснение
решений модели и исследование качества объяснений и обоснованного доверия к ним.
Домен, датасет, target и протокол оценки согласуются до реализации ML.
[Паспорт v0.1 и выбор данных (MLAF-1)](docs/mlaf-1/README.md) переданы на review.

Репозиторий: [Kidukwe/explainable-anti-fraud-ml](https://github.com/Kidukwe/explainable-anti-fraud-ml).

## Что реализовано

Инфраструктурная основа: Python package, FastAPI, operational dashboard,
uv.lock, Ruff/pytest, Docker Compose, CI и шаблоны совместной разработки.
Добавлены генератор FDH, обучение моделей и загрузка CatBoost-бандла MLAF-24.
Backend хранит snapshot выбранных операций, полный CSV истории и модель
в памяти процесса. По ID операции рассчитываются исторические признаки и score.
Порог и версии возвращаются из загруженного бандла.

На локальном бандле пять контрольных операций проверены через API.
Score совпали с verification.json, абсолютная разница равна нулю.

| Endpoint | Поведение сейчас |
|---|---|
| GET /healthz | 200: процесс приложения работает |
| GET /readyz | 200 при загруженных данных и совместимой модели, иначе 503 |
| GET /api/v1/metrics | 503, metrics=null: оценка качества ещё не выполнялась |
| GET /api/v1/operations | Страница операций из snapshot; без доступных данных — 503 |
| POST /api/v1/predict | 200 со score, порогом и версиями, ошибки 422/404/503 |
| GET / | Страница состояния API и отсутствующих ML-результатов |
| GET /docs | Swagger с фактическими API-контрактами |

Сборка snapshot, настройка CatBoost и проверка контрольных операций описаны
в [руководстве интеграции](docs/mlaf-8-integration.md).

## Локальный запуск

Нужны Git, uv 0.10.4+, Python 3.12; Docker — для контейнерного запуска.
Команды выполняются из корня этого репозитория:

```bash
git clone https://github.com/Kidukwe/explainable-anti-fraud-ml.git
cd explainable-anti-fraud-ml
uv sync --frozen
env -u HISTORY_CSV_PATH -u CATBOOST_BUNDLE_PATH -u OPERATIONS_SNAPSHOT_PATH \
  uv run uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

Команда выше запускает API без настроенных артефактов. Для запуска с CatBoost
используйте [инструкцию MLAF-8](docs/mlaf-8-integration.md#локальный-запуск-backend-с-catboost)
и ML extra. Откройте [dashboard](http://127.0.0.1:8000/)
и [Swagger](http://127.0.0.1:8000/docs).
Если uv не находит Python 3.12, установите его командой `uv python install 3.12`.

### Smoke: увидеть отсутствие модели

Оставьте сервер работающим. Во втором терминале из корня репозитория выполните:

```bash
uv run --frozen python scripts/smoke.py
```

Успех — строка `PASS: API is alive; model and evaluation are explicitly absent.`
Скрипт проверяет HTTP-статусы и JSON, доступность dashboard и Swagger;
при неожиданном ответе или недоступном сервере завершается с ненулевым кодом.
Сценарий рассчитан на сервер без настроенных данных и модели.
Для него HISTORY_CSV_PATH, CATBOOST_BUNDLE_PATH и OPERATIONS_SNAPSHOT_PATH
должны быть незаданы при старте сервера. Проверка API с загруженным
CatBoost описана в руководстве MLAF-8.

В браузере откройте dashboard и нажмите «Обновить». Ожидается:
API — «Работает», модель — «Ещё не реализована», качество —
«Оценка ещё не выполнена. Метрики отсутствуют.»
В этом сценарии `/readyz` и `/api/v1/metrics` возвращают HTTP 503.
Оценка готовности с загруженным CatBoost возвращает HTTP 200. Проверять их через `curl --fail`
как успешные ответы нельзя. Остановка локального сервера — `Ctrl+C`.

Для ML-исследований доступны отдельные extras:

```bash
uv sync --frozen --extra ml --extra notebooks --extra xai
uv run --extra ml --extra notebooks --extra xai jupyter lab
```

Указывайте нужные extras и в исследовательских `uv run`: uv синхронизирует выбранный
состав окружения. Базовый API не требует ML, SHAP или Jupyter.

## Проверки и Docker

```bash
uv run --frozen --extra ml ruff check .
uv run --frozen --extra ml ruff format --check .
uv run --frozen --extra ml pytest
docker compose config --quiet
docker compose up --build --wait
curl --fail http://127.0.0.1:8000/healthz
uv run --frozen python scripts/smoke.py
docker compose down
```

Compose читает APP_PORT (по умолчанию 8000). Для другого порта скопируйте
.env.example в .env. На хосте порт привязан к 127.0.0.1. Контейнер работает
от непривилегированного пользователя; данные и модели не входят в build context.
Проверка Docker требует запущенного Engine. В контейнерном smoke без
настроенных артефактов ожидаются 503 на readiness и метриках.
Локальный прогон CatBoost выполняется по инструкции MLAF-8.
При изменённом APP_PORT передайте smoke адрес, например
`uv run --frozen python scripts/smoke.py --base-url http://127.0.0.1:8001`.
CI выполняет тот же smoke внутри контейнерного сценария и сохраняет ответы API и
логи контейнера в artifact `s1-smoke-<SHA>`; результаты Ruff/pytest — в job `quality`.

## Архитектура

Модульный монолит: `src/antifraud/` — ML-модули, `backend/` — HTTP,
`backend/static/` — HTML/CSS/JS dashboard. Один сервис без БД и отдельной frontend-сборки.
ML extras: pandas, NumPy, scikit-learn, CatBoost; XAI: SHAP; notebooks: Jupyter.
Имя Python-пакета `ozon-antifraud` сохранено и не обязано совпадать с именем репозитория.
[Архитектурное решение](docs/architecture.md), [контракты](docs/contracts.md),
[план эксплуатации](docs/deployment.md).

## Команда и разработка

- Кирилл (@Kidukwe): Tech Lead / ML — данные, baseline, validation.
- Илья (@chilldonald): ML — XAI, LLM и оценка объяснений; совместный выбор данных и split.
- Максим (@HazDeen): MLOps — окружение, Docker, CI/CD и эксплуатация.
- Алина (@lina596): backend / fullstack.
- Ксюша (@ksy78-lang): fullstack / аналитика.

Одна постоянная ветка `main`; короткие ветки задач → PR в main → независимое review.
Релизы отмечаются тегами; develop и постоянных веток направлений нет.
[Правила PR](CONTRIBUTING.md) и [ответственность / DoD](docs/team-workflow.md).
Актуальные назначения и спринт ведёт организатор; этот README не дублирует Kanban.

Для S1: ветка `feature/S1-bootstrap-verification` → PR в `main`;
независимое review и повторный запуск выполняет Алина (@lina596).
[Отчёт S1, фактические логи и чек-лист приёмки](docs/s1-verification.md).

## Ограничения

Синтетические результаты не доказывают production-качество. Анонимизация не устраняет
утечки между train/test. Порог выбирается на validation с учётом FP/FN и бюджета проверки.
SHAP не доказывает причинность или факт фрода. В предложении MVP локальная LLM
переводит структурированный SHAP в текст и не принимает решение о fraud.
LLM-as-a-Judge — возможное последующее расширение; LLM не является источником истины.
VPS, публичное приложение и CD пока не развёрнуты.
