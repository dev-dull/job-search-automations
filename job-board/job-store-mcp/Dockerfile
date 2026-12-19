# syntax=docker/dockerfile:1
#
# job-store-mcp: an MCP server in front of the job-store's HTTP API (#85).
# Build context is this directory (job-board/job-store-mcp).
#
#   docker build -t job-store-mcp .
#   docker run --rm -p 8080:8080 \
#     -e MCP_TOKEN="$(openssl rand -hex 32)" \
#     -e JOB_STORE_URL=http://job-store:5000 \
#     job-store-mcp
#
# Holds no data and no Anthropic key: it only calls the job-store.

FROM python:3.13-slim AS build
ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/opt/venv/bin:$PATH"
RUN python -m venv /opt/venv
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt

FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    HOME=/tmp \
    PORT=8080
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY *.py ./
RUN useradd --system --uid 1000 --no-create-home appuser
USER 1000
EXPOSE 8080
CMD ["python", "server.py"]
