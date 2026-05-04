"""
Credit Card Default Prediction — Flask Web Service

Endpoints:
  GET  /health   — liveness probe
  POST /predict  — return default prediction for a single client

A/B testing:
  Set AB_TEST_ENABLED=true to split traffic 50/50.
  Group A (v1): decision threshold 0.50 (default).
  Group B (v2): decision threshold 0.35 (higher Recall, lower Precision).
  Assignment is deterministic per X-Client-ID header; same client always
  lands in the same group. See AB_TESTING.md for the full statistical design.

Logging:
  All events are written as newline-delimited JSON to stdout.
  In production collected by Filebeat → Logstash → Elasticsearch.
"""

import hashlib
import json
import logging
import os
import time
import uuid

import joblib
import pandas as pd
from flask import Flask, g, jsonify, request

# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------

class _JsonFormatter(logging.Formatter):
    """Emit every log record as a single-line JSON object.

    Caller-supplied extra= fields are merged into the top-level object so
    that log-aggregation pipelines (ELK, Loki) can index them as fields.
    """

    _BUILTIN = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None)))

    def format(self, record: logging.LogRecord) -> str:
        entry: dict = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, val in record.__dict__.items():
            if key not in self._BUILTIN and not key.startswith("_"):
                entry[key] = val
        return json.dumps(entry, ensure_ascii=False, default=str)


def _configure_logging() -> logging.Logger:
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return logging.getLogger(__name__)


logger = _configure_logging()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

MODEL_PATH = os.getenv("MODEL_PATH", "src/sources/models/model.pkl")

FEATURE_NAMES = [
    "LIMIT_BAL", "SEX", "EDUCATION", "MARRIAGE", "AGE",
    "PAY_0", "PAY_2", "PAY_3", "PAY_4", "PAY_5", "PAY_6",
    "BILL_AMT1", "BILL_AMT2", "BILL_AMT3", "BILL_AMT4", "BILL_AMT5", "BILL_AMT6",
    "PAY_AMT1", "PAY_AMT2", "PAY_AMT3", "PAY_AMT4", "PAY_AMT5", "PAY_AMT6",
]

# ---------------------------------------------------------------------------
# A/B test config
# ---------------------------------------------------------------------------
# Group A = model v1 (threshold 0.50, current production baseline).
# Group B = model v2 (threshold 0.35, candidate — higher Recall at cost of
#           lower Precision; trades more false alarms for fewer missed defaults).
# Consistent hashing on X-Client-ID ensures the same client always lands in
# the same group across requests and server restarts.

AB_TEST_ENABLED = os.getenv("AB_TEST_ENABLED", "false").lower() == "true"
THRESHOLD_V1    = float(os.getenv("MODEL_V1_THRESHOLD", "0.50"))
THRESHOLD_V2    = float(os.getenv("MODEL_V2_THRESHOLD", "0.35"))


def _ab_group(client_id: str) -> str:
    """Deterministically assign client to 'A' or 'B' via SHA-256 hash (50/50)."""
    digest = int(hashlib.sha256(client_id.encode()).hexdigest(), 16)
    return "B" if digest % 2 else "A"


# ---------------------------------------------------------------------------
# App & model initialisation
# ---------------------------------------------------------------------------

app = Flask(__name__)

try:
    model = joblib.load(MODEL_PATH)
    logger.info("Model loaded", extra={"model_path": MODEL_PATH,
                                        "ab_test_enabled": AB_TEST_ENABLED})
    _model_loaded = True
except Exception as exc:
    model = None
    _model_loaded = False
    logger.error("Failed to load model", extra={"model_path": MODEL_PATH,
                                                  "error": str(exc)})


# ---------------------------------------------------------------------------
# Request / response logging hooks
# ---------------------------------------------------------------------------

@app.before_request
def _log_request():
    g.request_id = str(uuid.uuid4())
    g.start_time = time.perf_counter()
    logger.info(
        "http_request",
        extra={
            "request_id": g.request_id,
            "method": request.method,
            "path": request.path,
            "remote_addr": request.remote_addr,
            "content_length": request.content_length,
        },
    )


@app.after_request
def _log_response(response):
    duration_ms = round((time.perf_counter() - g.start_time) * 1000, 2)
    logger.info(
        "http_response",
        extra={
            "request_id": g.request_id,
            "method": request.method,
            "path": request.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
        },
    )
    return response


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fix_categories(record: dict) -> dict:
    """Mirror the preprocessing done during training.

    EDUCATION: undocumented values {0,5,6} → 4 (others)
    MARRIAGE:  undocumented value  {0}    → 3 (others)
    """
    fixed = dict(record)
    if fixed.get("EDUCATION") in {0, 5, 6}:
        fixed["EDUCATION"] = 4
    if fixed.get("MARRIAGE") == 0:
        fixed["MARRIAGE"] = 3
    return fixed


def _validate_input(data: dict) -> list[str]:
    """Return a list of error messages; empty list means input is valid."""
    errors = []
    missing = [f for f in FEATURE_NAMES if f not in data]
    if missing:
        errors.append(f"Missing fields: {missing}")
        return errors

    for f in FEATURE_NAMES:
        if not isinstance(data[f], (int, float)):
            errors.append(f"Field '{f}' must be numeric, got {type(data[f]).__name__}")

    return errors


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    """
    Liveness probe.

    Response 200:
        {"status": "ok", "model_loaded": true, "ab_test_enabled": false}
    Response 503 (model failed to load):
        {"status": "degraded", "model_loaded": false}
    """
    payload = {
        "status": "ok" if _model_loaded else "degraded",
        "model_loaded": _model_loaded,
        "ab_test_enabled": AB_TEST_ENABLED,
    }
    return jsonify(payload), (200 if _model_loaded else 503)


@app.post("/predict")
def predict():
    """
    Predict credit default for a single client.

    Optional request header:
        X-Client-ID: <stable identifier>   — used for A/B group assignment.
                                             If omitted, a random UUID is used
                                             (client may land in different groups
                                             across requests).

    Request body (application/json) — all 23 feature fields required (numeric).

    Response 200:
        {
            "prediction":    1,        // 0 = no default, 1 = default
            "probability":   0.7823,   // P(default) in [0, 1]
            "label":         "Default",
            "model_version": "v1"      // "v1" or "v2" (A/B group)
        }

    Response 400: {"error": "<validation message>"}
    Response 503: {"error": "Model is not available"}
    """
    if not _model_loaded:
        return jsonify({"error": "Model is not available"}), 503

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Request body must be valid JSON"}), 400

    errors = _validate_input(data)
    if errors:
        return jsonify({"error": "; ".join(errors)}), 400

    # A/B group assignment — deterministic per client, random per request if
    # no X-Client-ID is provided.
    client_id = request.headers.get("X-Client-ID") or g.request_id
    ab_group = _ab_group(client_id) if AB_TEST_ENABLED else "A"
    threshold = THRESHOLD_V2 if ab_group == "B" else THRESHOLD_V1
    model_version = "v2" if ab_group == "B" else "v1"

    data = _fix_categories(data)
    features = pd.DataFrame([[data[f] for f in FEATURE_NAMES]], columns=FEATURE_NAMES)

    probability = float(model.predict_proba(features)[0][1])
    prediction = int(probability >= threshold)
    label = "Default" if prediction == 1 else "No Default"

    logger.info(
        "prediction",
        extra={
            "request_id": g.request_id,
            "client_id": client_id,
            "ab_group": ab_group,
            "model_version": model_version,
            "threshold": threshold,
            "prediction": prediction,
            "probability": round(probability, 4),
        },
    )

    return jsonify({
        "prediction": prediction,
        "probability": round(probability, 4),
        "label": label,
        "model_version": model_version,
    })


# ---------------------------------------------------------------------------
# Entry point (dev only — production uses gunicorn)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=False)
