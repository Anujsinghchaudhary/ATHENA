# One image for the API, the Celery worker, the Streamlit UI and the migrate job.
FROM ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a AS uv

FROM python:3.14.11-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

COPY --from=uv /uv /usr/local/bin/uv
RUN useradd --create-home --uid 10001 athena \
    && install -d -m 0700 -o athena -g athena /var/lib/athena-secrets /var/lib/athena-console
WORKDIR /app

# Dependencies first (cached layer), exactly as pinned in uv.lock.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

USER athena
# Download the ONNX embedding model at build time so the stack runs offline afterwards.
RUN python -c "from chromadb.utils.embedding_functions import DefaultEmbeddingFunction as E; print(len(E()(['warm up'])[0]))"

COPY --chown=athena:athena knowledge ./knowledge
COPY --chown=athena:athena tests/cassettes/llm ./tests/cassettes/llm
# Console theme; Streamlit reads .streamlit/config.toml from its working directory.
COPY --chown=athena:athena .streamlit ./.streamlit

EXPOSE 8000 8501
