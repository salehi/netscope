FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

# Python plus uv. Also used to refresh uv.lock (see doc/setup.md).
FROM python:3.14-slim AS base
COPY --from=uv /uv /bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1

FROM base
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
ENV PATH="/app/.venv/bin:$PATH"

COPY server.py cli.py ./
COPY domain/ domain/
COPY html/ html/

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
