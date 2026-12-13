FROM python:3.13-slim
# Runtime user. /app and its virtualenv stay root-owned and world-readable,
# so the server cannot modify its own code.
RUN groupadd --system valt \
    && useradd --system --gid valt --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin valt
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.11.0 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE.md ./
RUN uv sync --locked --no-dev --extra server --no-install-project
COPY src/ src/
COPY alembic/ alembic/
COPY alembic.ini .
RUN uv sync --locked --no-dev --extra server
ENV PATH="/app/.venv/bin:$PATH"
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh
USER valt:valt
ENTRYPOINT ["./entrypoint.sh"]
