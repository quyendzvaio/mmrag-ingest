# syntax=docker/dockerfile:1.7

ARG RUST_IMAGE=rust:1.91-bookworm@sha256:c1e5f19e773b7878c3f7a805dd00a495e747acbdc76fb2337a4ebf0418896b33
ARG DEBIAN_IMAGE=debian:bookworm-slim@sha256:abd67ffcfa541b485a3dff59865ab629aa048a6c613e639d36e7456b0b229241
ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:d29f48a31a8b408ed19272ca1e7b10ebae13b240a27e862d3d4217c528e2e0c3
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.16@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d

FROM ${UV_IMAGE} AS uv-bin

FROM ${RUST_IMAGE} AS rust-builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY rust ./rust
RUN cargo build --locked --release --bin mmrag-ingest-rs

# Rust-only control plane. This remains useful even when every optional worker is absent.
FROM ${DEBIAN_IMAGE} AS lite
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=rust-builder /build/target/release/mmrag-ingest-rs /usr/local/bin/mmrag-ingest
WORKDIR /app
COPY sites ./sites
ENV MMRAG_WORKERS_ENABLED=0
ENTRYPOINT ["mmrag-ingest"]

# Dependency-only builders deliberately skip installing this mixed Rust/Python project.
# Workers run the pure Python source through PYTHONPATH and therefore do not carry a second
# copy of the native module, Cargo artifacts, headers, uv, pip or build tools.
FROM ${PYTHON_IMAGE} AS python-deps
ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/mmrag-venv \
    UV_PYTHON=/usr/local/bin/python3 \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
COPY --from=uv-bin /uv /uvx /usr/local/bin/
WORKDIR /build
COPY pyproject.toml uv.lock ./

FROM python-deps AS balanced-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --extra balanced \
 && rm -rf /opt/mmrag-venv/lib/python3.11/site-packages/cv2 \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python.libs \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python_headless.libs \
 && uv pip install --python /opt/mmrag-venv/bin/python --reinstall --no-deps \
      opencv-python-headless==4.12.0.88 \
 && find /opt/mmrag-venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

FROM python-deps AS browser-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --extra browser-minimal \
 && find /opt/mmrag-venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

FROM python-deps AS crawl4ai-browser-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --extra browser \
 && rm -rf /opt/mmrag-venv/lib/python3.11/site-packages/cv2 \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python.libs \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python_headless.libs \
 && uv pip install --python /opt/mmrag-venv/bin/python --reinstall --no-deps \
      opencv-python-headless==4.12.0.88 \
 && find /opt/mmrag-venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

FROM python-deps AS local-layout-deps
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project \
      --extra balanced --extra documents-local \
 && rm -rf /opt/mmrag-venv/lib/python3.11/site-packages/cv2 \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python.libs \
           /opt/mmrag-venv/lib/python3.11/site-packages/opencv_python_headless.libs \
 && uv pip install --python /opt/mmrag-venv/bin/python --reinstall --no-deps \
      opencv-python-headless==4.12.0.88 \
 && find /opt/mmrag-venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

FROM ${PYTHON_IMAGE} AS worker-runtime
ENV PATH=/opt/mmrag-venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONNOUSERSITE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    HF_HOME=/models/huggingface \
    FASTEMBED_CACHE_PATH=/models/fastembed \
    TORCH_HOME=/models/torch
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY src ./src
COPY sites ./sites
RUN mkdir -p /app/data /models /tmp/mmrag-workers

# Default operational image: Rust CLI plus the CPU-first ONNX worker. It excludes
# Crawl4AI, Playwright, Docling local models, Torch and LibreOffice.
FROM worker-runtime AS balanced
COPY --from=balanced-deps /opt/mmrag-venv /opt/mmrag-venv
COPY --from=rust-builder /build/target/release/mmrag-ingest-rs /usr/local/bin/mmrag-ingest
ENV MMRAG_WORKERS_ENABLED=1 \
    MMRAG_WORKERS_AUTOSTART=1
ENTRYPOINT ["mmrag-ingest"]

# Browser escalation is a separate image and still preserves Crawl4AI. It only connects
# to Obscura CDP; Playwright browser binaries are never installed here.
FROM worker-runtime AS browser-worker
COPY --from=browser-deps /opt/mmrag-venv /opt/mmrag-venv
ENTRYPOINT ["python", "-m", "mmrag_ingest.workers", "browser"]

# Compatibility adapter for websites that need Crawl4AI-specific hooks. Most browser
# rendering should use browser-worker to avoid LiteLLM/OpenAI/Patchright dependencies.
FROM worker-runtime AS crawl4ai-browser-worker
COPY --from=crawl4ai-browser-deps /opt/mmrag-venv /opt/mmrag-venv
ENTRYPOINT ["python", "-m", "mmrag_ingest.workers", "browser"]

# Heavy local layout is opt-in. Torch/Docling/LibreOffice live only in this image.
FROM worker-runtime AS local-layout-worker
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      fonts-dejavu-core libreoffice-core libreoffice-writer libreoffice-calc \
      libreoffice-impress poppler-utils \
 && rm -rf /var/lib/apt/lists/*
COPY --from=local-layout-deps /opt/mmrag-venv /opt/mmrag-venv
ENTRYPOINT ["python", "-m", "mmrag_ingest.workers", "ml"]
