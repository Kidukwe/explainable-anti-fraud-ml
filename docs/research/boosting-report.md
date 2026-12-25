# MLAF-13 · CatBoost и сравнение с baseline

Кирилл. Реализована рабочая версия бустинга для передачи в MLAF-9 и MLAF-18.
FDH из MLAF-12 принят в main. Контрольный baseline — версия
`baseline-logreg-v1-5ad89b214cc1` из [PR #12](https://github.com/Kidukwe/explainable-anti-fraud-ml/pull/12).
Его метрики повторно рассчитаны в этом эксперименте. Итоговую таблицу
предстоит подтвердить после независимой приёмки MLAF-4 и рабочей версии
протокола MLAF-2. Ответ преподавателя по MLAF-3 пока ожидается.

## Воспроизведение

Используем полный CSV по [MLAF-12](../data/acquisition.md#полная-конфигурация),
версия SHA-256 `4f04feb3195e896df50f5047020dfbc54592345ed3bf4f064f2e9d6ca2e6153e`.
В отдельной рабочей копии MLAF-4 собрать бандл baseline по её инструкции.
Если baseline уже собран, достаточно пути к его каталогу. Из корня MLAF-13
выполнить (пути к CSV и baseline можно заменить на фактические):

```bash
uv sync --frozen --extra ml
uv run --frozen --extra ml python -m antifraud.models.train_catboost \
  --csv ../ozon-antifraud-mlaf-12/artifacts/mlaf-12-full-2026-12-05/run-1.csv \
  --baseline-bundle ../ozon-antifraud-mlaf-4/artifacts/mlaf-4-baseline-v1 \
  --output artifacts/mlaf-13-catboost-v1
```

Повторная сборка требует нового выходного каталога. CLI сверяет SHA-256 CSV
с манифестом MLAF-12, размер таблицы, хеш сохранённой модели baseline, её
версию данных, вход, границы split, бюджет и задержку меток. Контрольный
baseline оценивается заново, его счётчики и AP проверяются по metrics.json.
Для независимого повторения выполни ту же команду с `run-2.csv` и
`--output artifacts/mlaf-13-catboost-v1-repeat`, затем сравни
`metrics.json` и контрольные score двух сборок. Хеши CBM могут отличаться
из-за метаданных обучения.

## Эксперимент

| Окно | Интервал, правая граница исключена | Операции | Fraud | Prevalence |
| --- | --- | ---: | ---: | ---: |
| Train | 2018-05-01 — 2018-07-01 | 584 733 | 5 143 | 0,8795% |
| Validation | 2018-07-08 — 2018-08-01 | 229 411 | 2 022 | 0,8814% |
| Test | 2018-08-08 — 2018-10-01 | 517 457 | 4 590 | 0,8870% |

Метки становятся доступными с моделируемой задержкой 7 суток. Train и
validation заканчиваются минимум за 7 суток до следующего окна.
Обе модели получают только сумму операции `TX_AMOUNT` в момент её совершения.
Значение передаётся без преобразований. ID нужен для дневной сортировки и
связи с операцией. Fraud-метка используется при обучении и оценке, сценарий
только для офлайн-срезов. Исторические признаки, абсолютные временные поля и
информация из будущего в эти модели не входят. Дисбаланс сохранён без
ресэмплинга и весов классов.

CatBoostClassifier на CPU, seed 42, 250 итераций, learning_rate 0,05, Logloss,
4 потока. Ограниченная настройка глубины на validation. Остальные параметры
заданы версией библиотеки.

| Глубина | Validation Precision@K | Validation Recall@K | AP |
| --- | ---: | ---: | ---: |
| 4 | 21,89% | 24,98% | 0,140431 |
| 6 | 21,89% | 24,98% | 0,140311 |

Выбрана глубина 4: recall одинаков, AP выше. При дальнейшем равенстве выбран
бы более простой вариант. Модель и порог фиксируются до оценки test. Обучение
и выбор глубины используют данные train и метрики validation, test участвует
только в оценке зафиксированной конфигурации.

## Сравнение при дневном бюджете 1%

`K_day = ceil(0.01 × N_day)`. Сортировка по score DESC, при равенстве по
числовому TRANSACTION_ID ASC. Precision и recall по суммарным счётчикам
за период. AP вычисляется sklearn average_precision_score.

| Окно | Модель | K | TP | FP | FN | TN | Precision@K | Recall@K | AP |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Validation | LogisticRegression | 2 307 | 504 | 1 803 | 1 518 | 225 586 | 21,85% | 24,93% | 0,249700 |
| Validation | CatBoost | 2 307 | 505 | 1 802 | 1 517 | 225 587 | 21,89% | 24,98% | 0,140431 |
| Test | LogisticRegression | 5 204 | 1 125 | 4 079 | 3 465 | 508 788 | 21,62% | 24,51% | 0,245579 |
| Test | CatBoost | 5 204 | 1 122 | 4 082 | 3 468 | 508 785 | 21,56% | 24,44% | 0,138969 |

Recall по итоговым сценариям на test (все сценарии из общей очереди):

| Сценарий | Fraud | TP baseline | Recall baseline | TP CatBoost | Recall CatBoost |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 280 | 280 | 100% | 280 | 100% |
| 2 | 2 929 | 28 | 0,96% | 28 | 0,96% |
| 3 | 1 381 | 817 | 59,16% | 814 | 58,94% |

На test CatBoost нашёл на 3 fraud меньше при том же числе проверок и
получил более низкий AP. Гипотеза о выигрыше бустинга с той же схемой
признаков в этом эксперименте не получила подтверждения. На validation CatBoost
дал 243 разных score для 18 409 различных сумм. Группировка разных сумм
в один score может быть одним из факторов снижения AP. По сценарию 2
обе модели слабы. Польза истории остаётся гипотезой для отдельного
контролируемого эксперимента на development/validation. Синтетические
сценарии ограничивают перенос результатов.

### Глобальный порог одиночной оценки

Порог CatBoost `0.02022641050299427` выбран по K-му наибольшему validation
score, где K = 2 307, правило `score >= threshold`. На validation 1 790
score строго выше порога и 887 равны ему. Поэтому классификация этим
порогом выбирает 2 677 операций, тогда как дневная очередь ограничена
2 307. Фиксированный порог предназначен для карточки отдельной операции;
дневной бюджет проверок реализуется ранжированием отдельно.

| Окно | Модель | Выбрано | TP | FP | FN | TN |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Validation | LogisticRegression | 2 307 | 503 | 1 804 | 1 519 | 225 585 |
| Validation | CatBoost | 2 677 | 511 | 2 166 | 1 511 | 225 223 |
| Test | LogisticRegression | 5 194 | 1 128 | 4 066 | 3 462 | 508 801 |
| Test | CatBoost | 6 070 | 1 148 | 4 922 | 3 442 | 507 945 |

Порог и различие бюджетов требуется учесть при дальнейшем UI review.
Score представляет выход predict_proba положительного класса. Калибровка
на реальном fraud и экономические стоимости ошибок не проверены.

## Бандл для Ильи

Файлы локального каталога `artifacts/mlaf-13-catboost-v1`:

| Файл | Назначение |
| --- | --- |
| model.cbm | Native CatBoost модель с именем признака |
| manifest.json | Версия модели, SHA-256 модели и данных, схема, split, seed, параметры, threshold, target class и шкалы |
| metrics.json | Результаты подбора на validation и сравнения на validation/test |
| verification.json | Три операции validation с ожидаемым score, флагом, raw margin, базой SHAP и вкладом суммы |

Версия CatBoost 1.2.10, Python 3.12.11, NumPy 2.5.4, pandas 2.3.3,
scikit-learn 1.9.1. Runtime требует CatBoost из ML extras.
Проверить модель и получить SHAP для выбранного amount можно следующим образом:

```python
from pathlib import Path

from catboost import Pool

from antifraud.models.baseline_bundle import sha256_file
from antifraud.models.catboost_bundle import load_catboost_bundle

csv_path = Path("artifacts/mlaf-12-full-2026-12-05/run-1.csv")
bundle = load_catboost_bundle(
    Path("artifacts/mlaf-13-catboost-v1"),
    dataset_version=sha256_file(csv_path),
)

# amount — значение TX_AMOUNT выбранной операции.
score = bundle.predict_score(amount)
pool = Pool([[amount]], feature_names=["TX_AMOUNT"])
values = bundle.model.get_feature_importance(pool, type="ShapValues")[0]
raw_margin = bundle.model.predict(pool, prediction_type="RawFormulaVal")[0]
base_value = values[-1]
contributions = values[:-1]
```

База + вклады равны raw margin с допуском 1e-8. Score в [0, 1] и raw margin
используют разные шкалы; SHAP описывает именно выход в raw margin. Это проверка
совместимости с CatBoost native SHAP. В MLAF-9 Илья формирует структуру
объяснения и шаблонный текст по этой модели. При одном входном признаке в
топе будет только один вклад. [CatBoost SHAP API](https://catboost.ai/docs/en/concepts/python-reference_catboost_get_feature_importance).

## Проверки и статус

Первый запуск сохранил модель `catboost-amount-v1-b2d0e01d09f9`,
SHA-256 CBM `2c14192d2329cae95200b7eba42637a472afe0d5c106e4d46440bebf14873aaa`.
После загрузки сверены score на всех 229 411 validation и 517 457 test
операциях с допуском 1e-12. Три контрольных случая прошли проверку
аддитивности native SHAP, максимальная абсолютная ошибка 5,77e-15.

Фактический лог первого запуска:

```text
train=584733, validation=229411
depth=4: recall=0.249753, AP=0.140431
depth=6: recall=0.249753, AP=0.140311
Frozen depth=4, threshold=0.02022641050299427
```

Второй полный запуск на `run-2.csv` воспроизвёл metrics.json, порог и все
746 868 оценки validation/test побитно. CBM-файлы имеют разные хеши
(у повторного `d5371eefcfb03a7e213758d7ee1845f9a1049c0ae4554576c0736fbabc9d0168`):
в метаданных различаются model_guid и train_finish_time. Каждая сборка
получает версию и хеш своего файла, а критерий воспроизведения эксперимента
сверяет score и метрики. Логи обоих запусков входят в локальный ZIP для передачи.

Ruff lint и format, 29 тестов в ML-окружении и проверка staged diff прошли.
При стандартной установке без ML extras — 26 passed, 3 skipped.

В Git хранятся код, тесты и отчёт. CSV, модель, бандл и фактические логи
сохраняются локально в artifacts. Сборка и сравнение готовы для независимого
повторного запуска Ильёй.
