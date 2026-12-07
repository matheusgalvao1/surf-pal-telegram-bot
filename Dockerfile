# Pinned to the uv that produced uv.lock; bump both together.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.6.10 /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first: this layer only rebuilds when the lockfile changes.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY skills ./skills
COPY prompt ./prompt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# The venv's bin/ holds both `surf-pal-bot` and the `surf-pal` MCP server, which
# the agent spawns as a subprocess.
ENV PATH="/app/.venv/bin:$PATH"

# Webhook server (long polling locally needs nothing to be exposed).
EXPOSE 8080

CMD ["surf-pal-bot"]
