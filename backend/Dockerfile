FROM python:3.12-slim AS artifacts
# Ship only the ONNX model artifact(s) into the runtime image — the
# models/ directory also contains training scripts and data that must
# not ship in the API image.
COPY models/ /models-src/
RUN mkdir -p /models && \
    cp /models-src/*.onnx /models/ 2>/dev/null || true

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

# Build context is the repository root so model artifacts ship in-image.
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/app ./app
COPY --from=artifacts /models/ /models/

ENV ONNX_SEPSIS_MODEL_PATH=/models/sepsis_tier_a.onnx \
    SCORE_AUDIT_LOG_PATH=/srv/logs/scoring_audit.jsonl

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
