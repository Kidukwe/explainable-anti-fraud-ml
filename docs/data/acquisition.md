# MLAF-12 · Получение данных для малого прогона FDH

Малый прогон выполнен в двух отдельных процессах. Параметры, версии среды и
хеши записаны в [manifest](data-manifest.json). Результаты сверки приведены в
[отчёте](validation-report.md).

## Источник

- [Fraud Detection Handbook · Transaction data simulator](https://fraud-detection-handbook.github.io/fraud-detection-handbook/Chapter_3_GettingStarted/SimulatedDataset.html).
- [Авторский ноутбук `SimulatedDataset.ipynb`](https://github.com/Fraud-Detection-Handbook/fraud-detection-handbook/blob/81cf7d1714bb7b2f5b496407d9055d91dc68dc25/Chapter_3_GettingStarted/SimulatedDataset.ipynb) зафиксирован на коммите `81cf7d1714bb7b2f5b496407d9055d91dc68dc25`.
- [LICENSE на том же коммите](https://github.com/Fraud-Detection-Handbook/fraud-detection-handbook/blob/81cf7d1714bb7b2f5b496407d9055d91dc68dc25/LICENSE) распространяет GPLv3 на код, в том числе код ноутбуков. Готовый raw — отдельный источник с открытым вопросом об условиях использования. Для локального прогона используем генератор. Таблицы и логи прогона храним вне Git. [Паспорт MLAF-1](../mlaf-1/project-passport.md).

## Как повторить прогон

Запускать из корня своей рабочей копии `ozon-antifraud` на ветке
`feature/MLAF-12-fdh-smoke`. Скрипт определяет `PROJECT_ROOT` по расположению
самого `fdh_smoke.py`, поэтому ищет ноутбук внутри этой же копии репозитория.
`artifacts/` игнорируется Git, поэтому после клонирования ноутбук нужно
получить отдельно. Он содержит авторский генератор, который создаст CSV локально.

Если ноутбука ещё нет, из корня рабочей копии выполнить:

```bash
mkdir -p artifacts/fdh-source
curl --fail --location --silent --show-error \
  https://raw.githubusercontent.com/Fraud-Detection-Handbook/fraud-detection-handbook/81cf7d1714bb7b2f5b496407d9055d91dc68dc25/Chapter_3_GettingStarted/SimulatedDataset.ipynb \
  --output artifacts/fdh-source/SimulatedDataset.ipynb
```

Перед запуском проверить SHA-256. При расхождении остановиться и проверить
источник файла. Окружение проверенного запуска — macOS arm64, Python 3.12.11,
NumPy 2.5.4 и pandas 2.3.3.

```bash
shasum -a 256 -c <<'EOF'
3906c03740e37ecf1606f548fa937a2e8664127f76a54edad43d1bd64e9a731b  artifacts/fdh-source/SimulatedDataset.ipynb
EOF
```

Когда проверка выведет `OK`, запустить:

```bash
uv sync --frozen --python 3.12.11 --extra ml
uv run --frozen --extra ml python src/antifraud/data/fdh_smoke.py --output artifacts/mlaf-12-smoke/run-1.csv
uv run --frozen --extra ml python src/antifraud/data/fdh_smoke.py --output artifacts/mlaf-12-smoke/run-2.csv
cmp artifacts/mlaf-12-smoke/run-1.csv artifacts/mlaf-12-smoke/run-2.csv
shasum -a 256 artifacts/mlaf-12-smoke/run-1.csv artifacts/mlaf-12-smoke/run-2.csv
```

Для повторного запуска используй новые имена выходных файлов. Скрипт
передаёт авторскому генератору 50 клиентов, 30 терминалов, 7 дней и радиус 30.
Сохранена дата по умолчанию `2018-04-01`. Перед записью операции сортируются
по `TX_DATETIME` и `TRANSACTION_ID`. Порядок столбцов и параметры записи CSV
закреплены в manifest.

В закреплённой версии `generate_dataset` использует `random_state=0` для
профилей клиентов и `random_state=1` для профилей терминалов. Для генерации
операций Python и NumPy получают seed из `CUSTOMER_ID`. При добавлении fraud
источником seed служит номер дня симуляции. Скрипт сохраняет эти правила.

## Полная конфигурация

Для локальной генерации используем параметры большого примера из авторского
ноутбука: 5000 клиентов, 10 000 терминалов, 183 дня и радиус 5. Дата начала
остаётся авторской, `2018-04-01`. После проверки ноутбука и установки
окружения по инструкции выше выполни два запуска из корня репозитория:

```bash
.venv/bin/python src/antifraud/data/fdh_smoke.py \
  --n-customers 5000 --n-terminals 10000 --nb-days 183 --r 5 \
  --output artifacts/mlaf-12-full-2026-12-05/run-1.csv
.venv/bin/python src/antifraud/data/fdh_smoke.py \
  --n-customers 5000 --n-terminals 10000 --nb-days 183 --r 5 \
  --output artifacts/mlaf-12-full-2026-12-05/run-2.csv
cmp artifacts/mlaf-12-full-2026-12-05/run-1.csv artifacts/mlaf-12-full-2026-12-05/run-2.csv
shasum -a 256 artifacts/mlaf-12-full-2026-12-05/run-{1,2}.csv
```

Сверь хеши с [манифестом полной генерации](data-manifest-full.json).
[Отчёт полной генерации](validation-report-full.md) фиксирует схему, сводки
по временным окнам и ограничения. Способ получения и окна подтверждает Илья
при приёмке MLAF-12.
