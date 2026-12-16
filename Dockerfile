FROM python:3.12-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

# Celery warns against running workers as root.
RUN useradd --create-home --uid 1000 app && chown -R app /app
USER app

CMD ["celery", "-A", "celery_app", "worker", "--queues=default", "--loglevel=INFO"]
