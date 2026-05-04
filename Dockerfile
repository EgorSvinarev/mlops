# ── Stage 1: dependency installation ──────────────────────────────────────
FROM python:3.11-slim AS deps

WORKDIR /install

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/deps -r requirements.txt

# ── Stage 2: runtime image ─────────────────────────────────────────────────
FROM python:3.11-slim

# Non-root user for security
RUN useradd --no-create-home --shell /bin/false appuser

WORKDIR /app

# Copy installed packages from build stage
COPY --from=deps /deps /usr/local

# Copy application code and model
COPY app/app.py        ./app.py
COPY src/sources/models/model.pkl ./model.pkl

# Tell the app where the model lives
ENV MODEL_PATH=/app/model.pkl

# Flask / gunicorn
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

USER appuser

EXPOSE 5000

# 4 workers — tune to 2×CPU+1 on real hardware
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--timeout", "60", "app:app"]
