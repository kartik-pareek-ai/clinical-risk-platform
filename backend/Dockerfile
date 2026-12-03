FROM python:3.12-slim AS artifacts
# Ship only the model artifacts into the runtime image — the models/
# directory also contains training scripts and data that must not ship
# in the API image.
COPY models/ /models-src/
RUN mkdir -p /models && \
    cp /models-src/*.onnx /models/ 2>/dev/null || true && \
    cp /models-src/sepsis_baseline.json /models/ 2>/dev/null || true

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

WORKDIR /srv

# Build context is the repository root so model artifacts ship in-image.
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/app ./app
COPY --from=artifacts /models/ /models/

# Non-root runtime user (uid/gid 1000) — matches the Kubernetes
# securityContext and keeps the container rootless in compose too.
RUN groupadd --system --gid 1000 app && \
    useradd --system --uid 1000 --gid app --no-create-home app && \
    mkdir -p /srv/logs && chown app:app /srv/logs
USER 1000:1000

ENV ONNX_SEPSIS_MODEL_PATH=/models/sepsis_tier_a.onnx \
    SCORE_AUDIT_LOG_PATH=/srv/logs/scoring_audit.jsonl \
    DRIFT_BASELINE_PATH=/models/sepsis_baseline.json

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
