FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH="/app/src" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY requirements.lock ./
RUN python -m venv /app/.venv \
    && /app/.venv/bin/python -c "import sys; assert sys.prefix == '/app/.venv' and sys.version_info[:2] == (3, 12)" \
    && /app/.venv/bin/python -m pip --require-virtualenv install \
       --disable-pip-version-check --no-cache-dir --require-hashes -r requirements.lock \
    && mkdir -p /state && chown 10001:10001 /state
COPY src ./src
COPY config ./config
COPY data ./data
COPY prompts ./prompts
COPY eval ./eval
COPY scripts/seed_sample.py ./scripts/seed_sample.py
USER 10001:10001
CMD ["python", "-m", "jobs.run_worker"]
