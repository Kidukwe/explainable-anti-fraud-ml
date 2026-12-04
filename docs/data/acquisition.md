# MLAF-12 · Получение данных для малого прогона FDH

Малый прогон выполнен в двух отдельных процессах. Параметры, версии среды и
хеши записаны в [manifest](data-manifest.json). Результаты сверки приведены в
[отчёте](validation-report.md).

## Источник

- [Fraud Detection Handbook · Transaction data simulator](https://fraud-detection-handbook.github.io/fraud-detection-handbook/Chapter_3_GettingStarted/SimulatedDataset.html).
- [Авторский ноутбук `SimulatedDataset.ipynb`](https://github.com/Fraud-Detection-Handbook/fraud-detection-handbook/blob/81cf7d1714bb7b2f5b496407d9055d91dc68dc25/Chapter_3_GettingStarted/SimulatedDataset.ipynb) зафиксирован на коммите `81cf7d1714bb7b2f5b496407d9055d91dc68dc25`.
- [LICENSE на том же коммите](https://github.com/Fraud-Detection-Handbook/fraud-detection-handbook/blob/81cf7d1714bb7b2f5b496407d9055d91dc68dc25/LICENSE) распространяет GPLv3 на код, в том числе код ноутбуков. Готовый raw — отдельный источник с открытым вопросом об условиях использования. Для локального прогона используем генератор. Таблицы и логи прогона храним вне Git. [Паспорт MLAF-1](../mlaf-1/project-passport.md).

## Как повторить прогон

Из корня репозитория положить закреплённый ноутбук по пути
`artifacts/fdh-source/SimulatedDataset.ipynb` и сверить SHA-256 с manifest.
При расхождении остановить прогон и проверить источник файла. Окружение
проверенного запуска — macOS arm64, Python 3.12.11, NumPy 2.5.4 и pandas 2.3.3.

```bash
shasum -a 256 artifacts/fdh-source/SimulatedDataset.ipynb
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

Полный набор оформляется отдельным manifest после согласования способа
получения. Результат малого прогона проверяет Илья.
