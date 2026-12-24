# MLAF-24 · Исторические признаки и сравнение трёх конфигураций CatBoost

Кирилл. Реализован воспроизводимый point-in-time feature pipeline для исторических признаков FDH, выполнено контролируемое сравнение трёх конфигураций CatBoost (`A`, `B`, `C`) при дневном бюджете 1% и задержке меток 7 суток, а также собран versioned bundle выбранной модели для последующей интеграции в SHAP (MLAF-9) и API/UI (MLAF-8 / MLAF-18).

## Зависимости и статус

- Данные: полный синтетический FDH из [MLAF-12](../data/data-manifest-full.json), принятый в `main`, SHA-256 `4f04feb3195e896df50f5047020dfbc54592345ed3bf4f064f2e9d6ca2e6153e` (1 754 155 строк).
- Контрольный baseline: `baseline-logreg-v1-5ad89b214cc1` из [PR #12](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/12) (на приёмке).
- Контрольный CatBoost на сумме: `catboost-amount-v1-b2d0e01d09f9` из [PR #14](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/14) (Draft PR на приёмке; данная ветка `experiment/MLAF-24-historical-features` ответвлена от его кандидата `9d9dabe` и переиспользует общие модули оценки и базовых параметров).
- Протокол оценки: [MLAF-2, PR #13](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/13) и согласование архитектуры/параметров преподавателем в MLAF-3 (18.12.2026: бюджет 1%, задержка меток 7 суток, temporal split).

## Воспроизведение

Из корня репозитория (или worktree `ozon-antifraud-mlaf-24`) при наличии `run-1.csv` из MLAF-12 и опциональных контрольных бандлов MLAF-4 / MLAF-13:

```bash
uv sync --frozen --extra ml
uv run --frozen --extra ml python -m antifraud.models.train_historical_catboost \
  --csv ../ozon-antifraud-mlaf-12/artifacts/mlaf-12-full-2026-12-05/run-1.csv \
  --baseline-bundle ../ozon-antifraud-mlaf-4/artifacts/mlaf-4-baseline-v1 \
  --control-catboost-bundle ../ozon-antifraud-mlaf-13/artifacts/mlaf-13-catboost-v1 \
  --output artifacts/mlaf-24-catboost-v1
```

CLI проверяет SHA-256 и число строк CSV по манифесту MLAF-12, отсутствие дублей `TRANSACTION_ID`, валидность `TX_AMOUNT`, созревание меток перед validation/test, совместимость и целостность переданных контрольных моделей и совпадение контрольных метрик MLAF-4 и MLAF-13 (Конфигурация `A`). Повторная сборка требует нового `--output`.

## Конфигурации признаков и защита от утечек

Временное разбиение (полуоткрытые интервалы по `TX_DATETIME` без указанной TZ):

| Окно | Интервал | Операции | Fraud | Prevalence |
| --- | --- | ---: | ---: | ---: |
| Прогрев | `[2018-04-01, 2018-05-01)` | 288 062 | 1 702 | 0,5908% |
| Train | `[2018-05-01, 2018-07-01)` | 584 733 | 5 143 | 0,8795% |
| Ожидание меток | `[2018-07-01, 2018-07-08)` | 67 517 | 598 | 0,8857% |
| Validation | `[2018-07-08, 2018-08-01)` | 229 411 | 2 022 | 0,8814% |
| Ожидание меток | `[2018-08-01, 2018-08-08)` | 66 975 | 626 | 0,9347% |
| Test | `[2018-08-08, 2018-10-01)` | 517 457 | 4 590 | 0,8870% |

Правила вычисления признаков (`src/antifraud/features/historical.py`):

1. Все исторические окна учитывают строго прошлые события `s < t` (`TX_DATETIME` до времени оцениваемой операции `t`). Одновременные события (`s == t`) и будущие события (`s > t`) исключаются.
2. При пустой истории счётчики событий равны `0`, а среднее суммы клиента `customer_tx_amount_mean_7d` принимает `NaN`/`null` (`missing`). Импутация `missing` выполняется медианой, обученной **только на `train`** (`52.38725464190981`, на `train` 1 639 пропусков, на `validation` 612).
3. Для `terminal_fraud_count_30d` дополнительно требуется созревание метки `s + 7 суток <= t` при окне `[t - 30 суток, t)`. Незрелые метки (`t - 7 суток < s < t`) не учитываются и не подменяются нулями. Ноль в счётчике означает отсутствие fraud среди доступных созревших меток.
4. `TRANSACTION_ID`, `CUSTOMER_ID`, `TERMINAL_ID`, `TX_TIME_SECONDS`, `TX_TIME_DAYS`, текущая метка `TX_FRAUD` и `TX_FRAUD_SCENARIO` исключены из входов модели.

Проверяемые конфигурации:

- **A (`amount_only`, схема `fdh-amount-v1`)**: `TX_AMOUNT`.
- **B (`event_history`, схема `fdh-historical-events-v1`)**: `TX_AMOUNT`, `customer_tx_count_24h` `[t - 24h, t)`, `customer_tx_amount_mean_7d` `[t - 7d, t)`, `terminal_tx_count_24h` `[t - 24h, t)`.
- **C (`event_and_terminal_fraud_history`, схема `fdh-historical-v1`)**: признаки `B` + `terminal_fraud_count_30d` (`[t - 30d, t)`, `s + 7d <= t`).

## Подбор параметров и выбор конфигурации на validation

Базовые параметры CatBoost идентичны MLAF-13 (`iterations=250`, `learning_rate=0.05`, `loss_function=Logloss`, `random_seed=42`, `task_type=CPU`, `thread_count=4`, без resampling и весов классов). Глубина `depth ∈ {4, 6}` и конфигурация выбирались исключительно по `validation` по критерию `(recall@K, AP, меньше признаков, меньше глубина)`:

| Конфигурация | Глубина | K | TP | FP | FN | Precision@K | Recall@K | AP |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | **4** | 2 307 | 505 | 1 802 | 1 517 | 21,89% | 24,98% | 0,140431 |
| A | 6 | 2 307 | 505 | 1 802 | 1 517 | 21,89% | 24,98% | 0,140311 |
| B | 4 | 2 307 | 615 | 1 692 | 1 407 | 26,66% | 30,42% | 0,249925 |
| B | **6** | 2 307 | 617 | 1 690 | 1 405 | 26,74% | 30,51% | 0,251738 |
| C | 4 | 2 307 | 1 098 | 1 209 | 924 | 47,59% | 54,30% | 0,468157 |
| C | **6** | 2 307 | 1 104 | 1 203 | 918 | 47,85% | 54,60% | 0,472676 |

По `validation` выбрана конфигурация **C** с `depth=6` и заморожен глобальный порог одиночной оценки `0.3317127681255883` (`K`-й наибольший validation score при `K = 2 307`).

## Сравнение трёх конфигураций при дневном бюджете 1%

Дневной бюджет `K_day = ceil(0.01 × N_day)`, сортировка `score DESC, TRANSACTION_ID ASC`.

### Итоговые метрики на validation (`229 411` операций, `2 022` fraud, `K = 2 307`)

| Модель | K | TP | FP | FN | TN | Precision@K | Recall@K | AP |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline LogReg (MLAF-4) | 2 307 | 504 | 1 803 | 1 518 | 225 586 | 21,85% | 24,93% | 0,249700 |
| CatBoost A (`TX_AMOUNT`, depth=4) | 2 307 | 505 | 1 802 | 1 517 | 225 587 | 21,89% | 24,98% | 0,140431 |
| CatBoost B (event history, depth=6) | 2 307 | 617 | 1 690 | 1 405 | 225 699 | 26,74% | 30,51% | 0,251738 |
| **CatBoost C** (+ terminal fraud 30d, depth=6) | 2 307 | **1 104** | **1 203** | **918** | 226 186 | **47,85%** | **54,60%** | **0,472676** |

Recall по сценариям на validation (`1`: 128 fraud; `2`: 1 230 fraud; `3`: 664 fraud):

| Модель | Recall сц. 1 | Recall сц. 2 | Recall сц. 3 |
| --- | ---: | ---: | ---: |
| Baseline LogReg | 100,00% (128/128) | 1,06% (13/1 230) | 54,67% (363/664) |
| CatBoost A | 100,00% (128/128) | 1,06% (13/1 230) | 54,82% (364/664) |
| CatBoost B | 100,00% (128/128) | 0,81% (10/1 230) | 72,14% (479/664) |
| **CatBoost C** | 68,75% (88/128) | **53,33% (656/1 230)** | 54,22% (360/664) |

### Итоговые метрики на test (`517 457` операций, `4 590` fraud, `K = 5 204`)

> [!IMPORTANT]
> Ограничение интерпретации: окно `test` уже оценивалось ранее для исходного контроля в [PR #12 (MLAF-4)](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/12) и [PR #14 (MLAF-13)](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/14). В MLAF-24 параметры, признаки, импутация и порог не подбирались по `test`, однако `test` не является новым нетронутым holdout-срезом.

| Модель | K | TP | FP | FN | TN | Precision@K | Recall@K | AP |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline LogReg (MLAF-4) | 5 204 | 1 125 | 4 079 | 3 465 | 508 788 | 21,62% | 24,51% | 0,245579 |
| CatBoost A (`TX_AMOUNT`, depth=4) | 5 204 | 1 122 | 4 082 | 3 468 | 508 785 | 21,56% | 24,44% | 0,138969 |
| CatBoost B (event history, depth=6) | 5 204 | 1 324 | 3 880 | 3 266 | 508 987 | 25,44% | 28,85% | 0,238350 |
| **CatBoost C** (+ terminal fraud 30d, depth=6) | 5 204 | **2 539** | **2 665** | **2 051** | 510 202 | **48,79%** | **55,32%** | **0,465191** |

Recall по сценариям на test (`1`: 280 fraud; `2`: 2 929 fraud; `3`: 1 381 fraud):

| Модель | Recall сц. 1 | Recall сц. 2 | Recall сц. 3 |
| --- | ---: | ---: | ---: |
| Baseline LogReg | 100,00% (280/280) | 0,96% (28/2 929) | 59,16% (817/1 381) |
| CatBoost A | 100,00% (280/280) | 0,96% (28/2 929) | 58,94% (814/1 381) |
| CatBoost B | 100,00% (280/280) | 0,55% (16/2 929) | **74,44% (1 028/1 381)** |
| **CatBoost C** | 75,00% (210/280) | **52,68% (1 543/2 929)** | 56,92% (786/1 381) |

Дополнительный глобальный порог одиночной оценки (зафиксированный на `validation`):
- `A` (`0.02022641050299427`): на test выбрано 6 070 операций (TP=1 148, FP=4 922, FN=3 442).
- `B` (`0.02321839773218291`): на test выбрано 4 897 операций (TP=1 320, FP=3 577, FN=3 270).
- `C` (`0.3317127681255883`): на test выбрано 5 211 операций (TP=2 551, FP=2 660, FN=2 039, Precision=48,95%, Recall=55,58%).

Наблюдения:
1. История событий без меток (`B`) улучшает приоритизацию относительно `A`: на test общий Recall@1% вырос с 24,44% до 28,85%, AP с 0,138969 до 0,238350, главным образом за счёт сценария 3 (рост recall с 58,94% до 74,44% при появлении среднего чека клиента `customer_tx_amount_mean_7d`), но сценарий 2 остался на уровне 0,55% (16/2 929).
2. Признак созревших меток терминала (`C`) увеличил recall сценария 2 на test с 0,96% (28/2 929) до **52,68%** (1 543/2 929), общий Recall@1% до **55,32%** (2 539/4 590), Precision@1% до **48,79%** и AP до **0,465191**.
3. При жёстком дневном бюджете 1% (5 204 проверки на test) рост доли обнаруженных операций сценария 2 вытесняет часть пограничных операций сценария 1 (recall 100% → 75,00%) и сценария 3 (74,44% → 56,92%) при значительном суммарном росте TP (+1 417 относительно `A`).
4. Ограничение моделируемой задержки 7 суток сохраняется: первые 7 суток компрометации терминала счётчик `terminal_fraud_count_30d` не видит. Кроме того, результаты относятся к синтетическому генератору FDH и не доказывают переносимость на реальный трафик.

## Версионированный бандл и воспроизводимый pipeline для offline/API

Локальный каталог `artifacts/mlaf-24-catboost-v1` (вне Git):

| Файл | Назначение |
| --- | --- |
| `model.cbm` | Native CatBoost модель `catboost-hist-c-v1-6944c0f96fdc` |
| `feature_schema.json` | Версия схемы `fdh-historical-v1`, определения признаков, окна, задержка 7 суток, train-медиана импутации |
| `manifest.json` | Версии, SHA-256 модели/схемы/данных, параметры, порог `0.3317127681255883`, правило решения, зависимости и спецификация SHAP |
| `metrics.json` | Результаты подбора глубины на validation и полного сравнения A/B/C и контролей на validation/test |
| `verification.json` | 5 контрольных validation-операций (min, у порога, max, с пропуском `customer_tx_amount_mean_7d`, с `terminal_fraud_count_30d > 0`) |

Пример загрузки и вызова из backend/XAI:

```python
from pathlib import Path
import pandas as pd
from antifraud.models.baseline_bundle import sha256_file
from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle

csv_path = Path("artifacts/mlaf-12-full-2026-12-05/run-1.csv")
history_df = pd.read_csv(csv_path, parse_dates=["TX_DATETIME"])
bundle = load_historical_catboost_bundle(
    Path("artifacts/mlaf-24-catboost-v1"),
    dataset_version=sha256_file(csv_path),
)

scored = bundle.score_operation(history_df, operation_id="1013220")
shap_payload = bundle.explain_raw_margin(scored["raw_features"])
```

## Проверки

- Загрузка `model.cbm` и `feature_schema.json`, сравнение пакетных предсказаний до и после загрузки на всех 229 411 строках `validation` и 517 457 строках `test`: допуск `1e-12` пройден. Отдельно `score_operation` сравнили с пакетными предсказаниями на пяти контрольных validation-операциях с тем же допуском.
- Проверка нативного CatBoost `ShapValues` на `raw_margin` для 5 контрольных validation-операций (включая пропуск `customer_tx_amount_mean_7d` и ненулевой `terminal_fraud_count_30d`): максимальная ошибка аддитивности `7.99e-15` (допуск `1e-8`).
- Повторный полный прогон на `run-2.csv` (`catboost-hist-c-v1-55a1f3cc5a7a`, SHA-256 модели `3c9a5d44d9aea54f779f46bf9f8f72ec0c211ab13fe1386b3032b67dfa3ace22`): `feature_schema.json`, `metrics.json` и `verification.json` совпали побайтно с первым прогоном (`catboost-hist-c-v1-6944c0f96fdc`, SHA-256 модели `a97b9fb7648e8348575b7073558d609380c30dd0a860cad23fbc9cd0b102d703`, схемы `91d54c5ce7d855194eb4268fe580cd3470816228042bc4237fbe94bb54e4553f`), а score и SHAP-вклады 5 контрольных примеров совпали побитно (хеши `.cbm` различаются метаданными обучения CatBoost).
- Проверены unit/contract-тесты (`ruff check .`, `ruff format --check .`, `pytest`, `git diff --check`).
- CSV, веса, бандлы и логи обучения сохранены локально в `artifacts/` и не добавлены в Git.
