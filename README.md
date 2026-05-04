# Credit Card Default Prediction — ML Web Service

REST API на Flask, обслуживающий обученную scikit-learn модель для предсказания дефолта по кредитной карте.

**Docker Hub:** `egorsvinarevvv/credit-default-api:latest`

---

## Цели проекта

| Цель | Описание |
|------|----------|
| **ML-сервис** | Обернуть обученную модель (sklearn Pipeline: StandardScaler + LogisticRegression) в production-ready REST API с валидацией входных данных |
| **Контейнеризация** | Запускать сервис воспроизводимо через Docker / Docker Compose; обеспечить non-root пользователя и multi-stage сборку для минимального образа |
| **Наблюдаемость** | Структурированное JSON-логирование каждого запроса и ответа; сквозной `request_id` для трассировки через ELK-стек |
| **A/B-тестирование** | Инфраструктура для online-сравнения двух версий модели (разные decision threshold) с детерминированным разделением трафика по `X-Client-ID` |
| **Воспроизводимость** | Фиксированные версии зависимостей, модель в образе, запуск одной командой |

Подробное обоснование архитектурных решений, концепт RabbitMQ, ELK-стек, DVC/MLflow и бизнес-метрики — в [ARCHITECTURE.md](ARCHITECTURE.md).

Постановка A/B-теста, расчёт выборки и статистический анализ — в [AB_TESTING.md](AB_TESTING.md).

---

## Структура проекта

```
.
├── app/
│   └── app.py                  # Flask-приложение (JSON logging, A/B routing)
├── src/sources/
│   ├── data/UCI_Credit_Card.csv
│   └── models/model.pkl        # обученный Pipeline (scaler + classifier)
├── notebooks/
│   └── credit_default_prediction.ipynb   # обучение и оценка модели
├── nginx/
│   └── nginx.conf              # конфиг reverse-proxy для Docker Compose
├── requirements.txt
├── Dockerfile                  # multi-stage, non-root, gunicorn
├── docker-compose.yml          # ml-service + nginx
├── ARCHITECTURE.md             # архитектурные решения и концепты
├── AB_TESTING.md               # дизайн A/B-теста
└── README.md
```

---

## Быстрый старт

### Вариант 1 — Локально (Python 3.11+)

```bash
# 1. Создать и активировать виртуальное окружение
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

# 2. Установить зависимости
pip install -r requirements.txt

# 3. Запустить dev-сервер
python app/app.py
# Сервис доступен на http://localhost:5000

# Или через gunicorn (только Linux/macOS)
gunicorn --bind 0.0.0.0:5000 --workers 4 app.app:app
```

### Вариант 2 — Docker (одиночный контейнер)

```bash
# Собрать образ
docker build -t credit-default-api .

# Запустить
docker run -d -p 5000:5000 --name credit-api credit-default-api

# Или стянуть с Docker Hub и запустить без сборки
docker run -d -p 5000:5000 egorsvinarevvv/credit-default-api:latest

# Проверить
curl http://localhost:5000/health
```

### Вариант 3 — Docker Compose (ml-service + nginx)

```bash
# Запустить оба сервиса
docker compose up --build

# Сервис доступен через nginx на порту 80
curl http://localhost/health

# Просмотр JSON-логов ML-сервиса
docker compose logs -f ml-service

# Остановить
docker compose down
```

Схема сетевого потока:
```
Client → nginx:80 → ml-service:5000 (gunicorn, 4 workers)
```

### Вариант 4 — A/B-тест

```bash
docker run -d -p 5000:5000 \
  -e AB_TEST_ENABLED=true \
  -e MODEL_V2_THRESHOLD=0.35 \
  egorsvinarevvv/credit-default-api:latest
```

Передавайте `X-Client-ID` в запросах для стабильного попадания в группу. Поле `model_version` в ответе покажет, какая версия обслужила запрос.

---

## Переменные окружения

| Переменная | По умолчанию | Описание |
|-----------|--------------|----------|
| `MODEL_PATH` | `/app/model.pkl` | Путь к файлу модели внутри контейнера |
| `PORT` | `5000` | Порт (только для `python app/app.py`, gunicorn биндится отдельно) |
| `AB_TEST_ENABLED` | `false` | Включить A/B-разделение трафика |
| `MODEL_V1_THRESHOLD` | `0.50` | Порог принятия решения для группы A |
| `MODEL_V2_THRESHOLD` | `0.35` | Порог принятия решения для группы B |

---

## API

### GET /health

Liveness probe. Возвращает 200, если модель загружена, и 503 иначе.

```bash
curl http://localhost:5000/health
```

**Response 200**
```json
{
  "status": "ok",
  "model_loaded": true,
  "ab_test_enabled": false
}
```

**Response 503**
```json
{
  "status": "degraded",
  "model_loaded": false,
  "ab_test_enabled": false
}
```

---

### POST /predict

Принимает JSON-объект с 23 признаками клиента и возвращает предсказание дефолта.

**Заголовки запроса**
```
Content-Type: application/json
X-Client-ID: <опционально — стабильный идентификатор для A/B>
```

**Тело запроса — все поля обязательны, тип numeric**

| Поле | Тип | Описание |
|------|-----|----------|
| `LIMIT_BAL` | int | Кредитный лимит (тайваньский доллар) |
| `SEX` | int | 1 = мужской, 2 = женский |
| `EDUCATION` | int | 1 = аспирантура, 2 = университет, 3 = школа, 4 = другое |
| `MARRIAGE` | int | 1 = женат/замужем, 2 = холост/не замужем, 3 = другое |
| `AGE` | int | Возраст в годах |
| `PAY_0` … `PAY_6` | int | Статус погашения за месяцы сент–апр: −2 = нет потребления, −1 = оплачено полностью, 0 = возобновляемый кредит, 1–8 = месяцев просрочки |
| `BILL_AMT1` … `BILL_AMT6` | float | Сумма счёта-выписки за месяцы сент–апр (NT доллар) |
| `PAY_AMT1` … `PAY_AMT6` | float | Сумма предыдущего платежа за месяцы сент–апр (NT доллар) |

**Пример запроса — клиент с высоким риском дефолта**

```bash
curl -X POST http://localhost:5000/predict \
  -H "Content-Type: application/json" \
  -H "X-Client-ID: client-00042" \
  -d '{
    "LIMIT_BAL": 20000,
    "SEX": 2, "EDUCATION": 2, "MARRIAGE": 1, "AGE": 24,
    "PAY_0": 2, "PAY_2": 2, "PAY_3": -1, "PAY_4": -1, "PAY_5": -2, "PAY_6": -2,
    "BILL_AMT1": 3913, "BILL_AMT2": 3102, "BILL_AMT3": 689,
    "BILL_AMT4": 0,    "BILL_AMT5": 0,    "BILL_AMT6": 0,
    "PAY_AMT1": 0, "PAY_AMT2": 689, "PAY_AMT3": 0,
    "PAY_AMT4": 0, "PAY_AMT5": 0,   "PAY_AMT6": 0
  }'
```

**Response 200**
```json
{
  "label": "Default",
  "model_version": "v1",
  "prediction": 1,
  "probability": 0.7823
}
```

**Пример запроса — клиент с низким риском дефолта**

```bash
curl -X POST http://localhost:5000/predict \
  -H "Content-Type: application/json" \
  -H "X-Client-ID: client-00099" \
  -d '{
    "LIMIT_BAL": 500000,
    "SEX": 1, "EDUCATION": 1, "MARRIAGE": 2, "AGE": 35,
    "PAY_0": -1, "PAY_2": -1, "PAY_3": -1, "PAY_4": -1, "PAY_5": -1, "PAY_6": -1,
    "BILL_AMT1": 45000, "BILL_AMT2": 38000, "BILL_AMT3": 42000,
    "BILL_AMT4": 35000, "BILL_AMT5": 29000, "BILL_AMT6": 31000,
    "PAY_AMT1": 45000, "PAY_AMT2": 38000, "PAY_AMT3": 42000,
    "PAY_AMT4": 35000, "PAY_AMT5": 29000, "PAY_AMT6": 31000
  }'
```

**Response 200**
```json
{
  "label": "No Default",
  "model_version": "v1",
  "prediction": 0,
  "probability": 0.0412
}
```

**Поля ответа**

| Поле | Тип | Описание |
|------|-----|----------|
| `prediction` | int | 0 = нет дефолта, 1 = дефолт |
| `probability` | float | P(дефолт) в диапазоне [0, 1] |
| `label` | string | `"Default"` или `"No Default"` |
| `model_version` | string | `"v1"` или `"v2"` — версия, обслужившая запрос |

**Response 400** — ошибка валидации
```json
{ "error": "Missing fields: ['AGE', 'PAY_0']" }
```

**Response 503** — модель не загружена
```json
{ "error": "Model is not available" }
```

---

## Логирование

Сервис выводит структурированные JSON-логи в stdout (newline-delimited JSON). Каждая строка — самодостаточный JSON-объект; поле `request_id` является сквозным идентификатором для трассировки.

**Запрос:**
```json
{"ts": "2026-05-04T12:00:01", "level": "INFO", "msg": "http_request", "request_id": "a1b2c3d4", "method": "POST", "path": "/predict", "remote_addr": "172.18.0.1"}
```

**Предсказание:**
```json
{"ts": "2026-05-04T12:00:01", "level": "INFO", "msg": "prediction", "request_id": "a1b2c3d4", "ab_group": "A", "model_version": "v1", "threshold": 0.5, "prediction": 1, "probability": 0.7823}
```

**Ответ:**
```json
{"ts": "2026-05-04T12:00:01", "level": "INFO", "msg": "http_response", "request_id": "a1b2c3d4", "status_code": 200, "duration_ms": 18.4}
```

---

## Docker Hub

Образ опубликован на Docker Hub:

```
egorsvinarevvv/credit-default-api:latest
```

```bash
# Стянуть и запустить
docker pull egorsvinarevvv/credit-default-api:latest
docker run -d -p 5000:5000 egorsvinarevvv/credit-default-api:latest

# Пересобрать и запушить (после изменений)
docker build -t egorsvinarevvv/credit-default-api:latest .
docker push egorsvinarevvv/credit-default-api:latest
```

---

## Воспроизводимость

| Аспект | Решение |
|--------|---------|
| Зависимости | Зафиксированные версии в `requirements.txt` (flask==3.1.0, scikit-learn==1.6.1, …) |
| Модель | `model.pkl` включён в Docker-образ; путь задаётся через `MODEL_PATH` |
| Сборка | Multi-stage Dockerfile: только runtime-артефакты в финальном образе |
| Пользователь | Non-root `appuser` в контейнере (least privilege) |
| Воспроизводимый запуск | `docker compose up --build` поднимает весь стек одной командой |
| Версионирование данных/моделей | В production — DVC + S3 (см. ARCHITECTURE.md) |
| Эксперименты | В production — MLflow Model Registry (см. ARCHITECTURE.md) |

---

## Конвертация модели в ONNX-ML

ONNX Runtime позволяет ускорить инференс в 2–5× при меньшем потреблении памяти.

```bash
pip install skl2onnx onnxruntime
```

```python
import joblib, numpy as np
from skl2onnx import convert_sklearn
from skl2onnx.common.data_types import FloatTensorType
import onnxruntime as rt

pipeline = joblib.load("src/sources/models/model.pkl")
initial_type = [("float_input", FloatTensorType([None, 23]))]
onnx_model = convert_sklearn(pipeline, initial_types=initial_type, target_opset=17)

with open("model.onnx", "wb") as f:
    f.write(onnx_model.SerializeToString())

# Проверить инференс
sess = rt.InferenceSession("model.onnx")
sample = np.zeros((1, 23), dtype=np.float32)
pred, proba = sess.run(None, {"float_input": sample})
print("ONNX prediction:", pred, proba)
```

---

## uWSGI + NGINX в production

```
Client
  │ HTTPS
  ▼
NGINX  (TLS termination, rate limiting, buffering)
  │ uwsgi protocol / HTTP
  ▼
uWSGI workers (4 pre-forked processes)
  │
  ▼
Flask app  →  sklearn model
```

NGINX конфигурируется через `nginx/nginx.conf`. uWSGI заменяет gunicorn там, где нужен unix-socket, graceful reload (`SIGHUP`) или более тонкая настройка воркеров.
