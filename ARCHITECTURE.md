# Architecture — Credit Card Default Prediction Service

---

## 1. Монолит vs микросервисы

### Выбранный подход: монолит

В данном учебном проекте реализован **монолитный** веб-сервис — одно Flask-приложение, которое загружает обученную модель и обслуживает запросы через HTTP.

**Обоснование выбора монолита:**

| Критерий | Монолит (текущий проект) | Микросервисы |
|----------|--------------------------|--------------|
| Сложность развёртывания | Один Docker-образ, один `docker run` | Несколько сервисов, оркестратор (Kubernetes/Swarm) |
| Latency | Нет сетевых hop-ов между компонентами | Каждый RPC-вызов добавляет latency |
| Отладка | Единый стектрейс, один лог-поток | Необходима трассировка (Jaeger, Zipkin) |
| Командный размер | Один разработчик / учебный проект | Оправдано при 5+ командах |
| ML-модель | Одна модель, один endpoint `/predict` | Логики для разбиения нет |

Монолит полностью покрывает требования: один POST-endpoint, одна модель, один источник трафика. Микросервисная архитектура добавила бы операционную сложность без реального выигрыша.

**Когда стоит перейти к микросервисам:**

- Появляются независимые команды, работающие с разными частями системы
- Нужна возможность масштабировать только компонент инференса (а не, например, компонент pre-processing)
- Требуется раздельный деплой и версионирование нескольких моделей
- Нагрузка различается по компонентам настолько, что единый процесс неэффективен

---

## 2. Брокер сообщений (концепт)

### Зачем RabbitMQ?

В текущем сервисе каждый запрос к `/predict` обрабатывается **синхронно**: клиент ждёт ответа. Это нормально для one-shot предсказаний с latency < 100 мс.

При масштабировании возникают два сценария, где синхронная модель ломается:

#### Сценарий 1 — Асинхронная батч-обработка

Банк хочет каждую ночь переоценивать риск по **миллиону** клиентов (scheduled re-scoring).

```
┌─────────────┐   publish job   ┌────────────┐   consume   ┌──────────────┐
│  Scheduler  │ ──────────────▶ │  RabbitMQ  │ ──────────▶ │  ML Workers  │
│ (cron/Airflow)│               │  Queue:    │             │ (N replicas) │
└─────────────┘                 │  scoring   │             └──────┬───────┘
                                └────────────┘                    │ results
                                                                   ▼
                                                         ┌─────────────────┐
                                                         │  Results DB /   │
                                                         │  S3 output file │
                                                         └─────────────────┘
```

Преимущества:
- Scheduler не ждёт результата (fire-and-forget)
- Количество workers масштабируется горизонтально независимо от API-сервера
- При сбое worker-а задание остаётся в очереди и будет перезапущено (dead-letter queue)

#### Сценарий 2 — Асинхронное логирование предсказаний

Каждое предсказание публикуется в отдельную очередь `predictions.log`. Отдельный consumer пишет их в data warehouse для последующего мониторинга дрейфа модели.

```
POST /predict
     │
     ├── sync response ──▶ клиент (< 100 мс)
     │
     └── publish event ──▶ RabbitMQ ──▶ Logger service ──▶ ClickHouse / BigQuery
```

Это изолирует критический путь (ответ клиенту) от некритичного (логирование), устраняя риск того, что медленная запись в БД замедлит API.

### Пример кода публикации события (Python + pika)

```python
import json
import pika

def publish_prediction_event(request_id: str, prediction: int, probability: float):
    connection = pika.BlockingConnection(
        pika.URLParameters(os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost/"))
    )
    channel = connection.channel()
    channel.queue_declare(queue="predictions.log", durable=True)
    channel.basic_publish(
        exchange="",
        routing_key="predictions.log",
        body=json.dumps({
            "request_id": request_id,
            "prediction": prediction,
            "probability": probability,
        }),
        properties=pika.BasicProperties(delivery_mode=2),  # persistent message
    )
    connection.close()
```

---

## 3. Логирование и мониторинг

### Формат логов (JSON)

Все события сервиса выводятся в **stdout** в формате **newline-delimited JSON** (NDJSON). Каждая строка — самодостаточный JSON-объект.

Пример лога входящего запроса:
```json
{"ts": "2026-05-04T12:00:00", "level": "INFO", "logger": "app.app", "msg": "http_request", "request_id": "a1b2c3d4", "method": "POST", "path": "/predict", "remote_addr": "172.18.0.1", "content_length": 512}
```

Пример лога ответа:
```json
{"ts": "2026-05-04T12:00:00", "level": "INFO", "logger": "app.app", "msg": "http_response", "request_id": "a1b2c3d4", "method": "POST", "path": "/predict", "status_code": 200, "duration_ms": 18.4}
```

Пример лога предсказания:
```json
{"ts": "2026-05-04T12:00:00", "level": "INFO", "logger": "app.app", "msg": "prediction", "request_id": "a1b2c3d4", "prediction": 1, "probability": 0.7823}
```

Поле `request_id` (UUID v4) присваивается каждому запросу в `before_request` и сквозь проходит по всем записям. Это позволяет восстановить полную трассу любого запроса в системе централизованного логирования.

### Сбор логов в production — ELK-стек

```
gunicorn stdout
     │ (Docker logging driver)
     ▼
Filebeat (sidecar/DaemonSet)
     │ ship over TLS
     ▼
Logstash (parse, enrich, route)
     │
     ▼
Elasticsearch (index & store)
     │
     ▼
Kibana (dashboards, alerts)
```

**Ключевые дашборды Kibana:**
- Количество запросов к `/predict` в минуту (QPS)
- Процент предсказаний класса `Default` (distribution shift alert)
- p50 / p95 / p99 latency (`duration_ms`)
- Количество ошибок 4xx / 5xx

**Alerting:**
- Если доля `prediction == 1` резко растёт → возможный data drift → автоматический Slack-alert
- Если `status_code == 503` → модель не загружена → PagerDuty on-call

---

## 4. Docker Compose

Файл `docker-compose.yml` в корне репозитория запускает два сервиса:

| Сервис | Образ | Роль |
|--------|-------|------|
| `ml-service` | `./Dockerfile` (gunicorn + Flask) | ML-инференс на порту 5000 |
| `nginx` | `nginx:1.25-alpine` | Reverse proxy, TLS termination, access logs |

NGINX выступает единственной точкой входа (порт 80). Все запросы проксируются на `ml-service:5000`. Access-логи NGINX дополняют JSON-логи приложения: они содержат байты ответа и upstream-время.

Запуск:
```bash
docker compose up --build
curl http://localhost/health
```

---

## 5. Инструменты MLOps (концепт)

### DVC (Data Version Control)

**Проблема:** Модель `model.pkl` и датасет `UCI_Credit_Card.csv` хранятся в Git-репозитории. При росте объёма данных (GB-уровень) это становится невозможным. Кроме того, Git не отслеживает, какая версия данных использовалась для обучения какой версии модели.

**Что даёт DVC:**
- Хранит данные и модели в удалённом хранилище (S3, GCS, Azure Blob, SSH), а в Git — только `.dvc`-указатели (легковесные метафайлы)
- Фиксирует пайплайн обучения (`dvc.yaml`): `dvc repro` воспроизведёт весь пайплайн, скачав нужные данные
- Позволяет делать `dvc checkout` для переключения между версиями датасета, как `git checkout` для кода

**Пример использования в данном проекте:**
```bash
dvc init
dvc add src/sources/data/UCI_Credit_Card.csv
dvc add src/sources/models/model.pkl
dvc remote add -d s3remote s3://my-bucket/dvc-store
dvc push   # загрузить данные в S3
```

После этого `git push` сохраняет только `.dvc`-файлы (~100 байт), а реальные данные живут в S3.

### MLflow (Tracking экспериментов)

**Проблема:** При итеративном обучении модели теряется связь между гиперпараметрами, метриками и артефактами (файлом модели). Нет ответа на вопрос «какая комбинация дала лучший F1?»

**Что даёт MLflow:**
- **MLflow Tracking** — логирует параметры, метрики и артефакты каждого запуска в централизованное хранилище
- **MLflow Model Registry** — версионирует модели и управляет их жизненным циклом (Staging → Production → Archived)
- **MLflow Projects** — упаковывает код обучения для воспроизводимых запусков

**Пример в данном проекте:**
```python
import mlflow

with mlflow.start_run():
    mlflow.log_param("n_estimators", 200)
    mlflow.log_param("max_depth", 6)
    mlflow.log_metric("f1_score", 0.681)
    mlflow.log_metric("roc_auc", 0.779)
    mlflow.sklearn.log_model(pipeline, "credit_default_model")
```

Все запуски видны в MLflow UI (`mlflow ui`), что позволяет выбрать лучшую модель для деплоя одним кликом и зарегистрировать её в Model Registry.

---

## 6. Бизнес-метрики

Технические метрики (F1, ROC-AUC) отражают качество модели на тестовой выборке, но не говорят заказчику (банку) ничего о денежном эффекте. Ниже — две бизнес-метрики с описанием расчёта.

### Метрика 1 — Снижение ожидаемых кредитных потерь (Expected Loss Reduction, ELR)

**Идея:** Банк несёт убыток, когда клиент по факту дефолтит, а модель этого не предсказала (False Negative). Наоборот, когда модель правильно предсказывает дефолт (True Positive), банк может отказать в кредите или снизить лимит — и таким образом избежать убытка.

**Формула:**

```
ELR = Σ (LIMIT_BAL_i × LGD) для всех True Positive_i
```

Где `LGD` (Loss Given Default) — доля кредитного лимита, которую банк не вернёт при дефолте (типично 40–60% для необеспеченных кредитов).

**Расчёт на выходах модели:**

```python
import numpy as np

def expected_loss_reduction(y_true, y_pred, limit_bal, lgd=0.50):
    true_positives = (y_true == 1) & (y_pred == 1)
    return np.sum(limit_bal[true_positives]) * lgd

# Пример:
# ELR модели = 3 200 000 NTD × 0.5 = 1 600 000 NTD сохранённых средств
# ELR наивной модели (всем отказать) = полный объём дефолтных кредитов
# ELR случайной модели ≈ 0
```

Чем выше ELR при фиксированном Recall (банк не хочет отказывать всем подряд), тем ценнее модель.

### Метрика 2 — Доля одобренных заявок при целевом уровне риска (Approval Rate @ Risk Threshold)

**Идея:** Банк хочет одобрять как можно больше клиентов, но держать долю реальных дефолтов среди одобренных ниже порога `R_target` (например, 5%).

**Формула:**

```
Approval Rate = |{i : P(default_i) < threshold}| / N_total
```

Где `threshold` подбирается так, чтобы среди одобренных (P < threshold) реальная доля дефолтов ≤ `R_target`.

**Расчёт:**

```python
def approval_rate_at_risk(y_true, proba, risk_target=0.05):
    from sklearn.metrics import precision_score
    # Бинарный поиск threshold: среди "одобренных" (proba < t) precision ≥ 1 - risk_target
    for threshold in np.arange(0.05, 0.95, 0.01):
        approved = proba < threshold
        if approved.sum() == 0:
            continue
        actual_default_rate = y_true[approved].mean()
        if actual_default_rate <= risk_target:
            approval_rate = approved.mean()
    return approval_rate  # доля клиентов, которым можно выдать кредит

# Пример интерпретации:
# Модель A: Approval Rate = 72% при дефолте ≤ 5% — хорошо
# Модель B: Approval Rate = 60% при дефолте ≤ 5% — хуже (упускает 12% клиентов)
```

Эта метрика напрямую связана с выручкой: каждый одобренный клиент приносит процентный доход, каждый отказанный — упущенная прибыль.

---

## Итоговая схема production-архитектуры (концепт)

```
                          ┌──────────────────────────────────────────────┐
                          │              Kubernetes cluster               │
                          │                                               │
  Client / Bank App ─────▶│  NGINX Ingress ──▶ ml-service (3 replicas)  │
                          │                          │                    │
                          │                          │ publish event      │
                          │                    RabbitMQ ──▶ Logger worker │
                          │                                    │          │
                          │                              ClickHouse       │
                          │                                               │
                          │  Filebeat ──▶ Logstash ──▶ Elasticsearch     │
                          │                                 │             │
                          │                              Kibana           │
                          └──────────────────────────────────────────────┘

  DVC (S3) ◀──── model.pkl / data.csv versioning
  MLflow   ◀──── experiment tracking, model registry
```
