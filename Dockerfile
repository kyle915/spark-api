FROM mirror.gcr.io/library/python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3

# Build deps needed to compile any C extensions / wheels in builder stage only.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libffi-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /uvx /usr/local/bin/

WORKDIR /code

COPY pyproject.toml uv.lock /code/

RUN uv sync --frozen --no-dev


FROM mirror.gcr.io/library/python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/code/.venv \
    PATH="/code/.venv/bin:$PATH"

# Runtime-only shared libraries:
#   libpq5            -> PostgreSQL client library
#   libgobject-2.0-0 / libpango-1.0-0 / libpangoft2-1.0-0 / libpangocairo-1.0-0 /
#   libcairo2 / libgdk-pixbuf-2.0-0 / libffi8 / shared-mime-info / fonts-liberation
#                     -> WeasyPrint runtime, used by recaps/pdf.py to render
#                        the recap PDF.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libgobject-2.0-0 \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libpangocairo-1.0-0 \
    libcairo2 \
    libgdk-pixbuf-2.0-0 \
    libffi8 \
    shared-mime-info \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /code

COPY --from=builder /code/.venv /code/.venv
COPY . /code

RUN chmod +x /code/scripts/entrypoint.sh

# Compile Python itself and our own code once, here. The base image comes with
# Python uncompiled and PYTHONDONTWRITEBYTECODE is set above, so otherwise every
# worker compiled all of it again on every start. (uv has already compiled the
# packages in .venv.)
RUN python -m compileall -q -j 0 -x '/\.venv/' /usr/local/lib/python3.* /code

EXPOSE 8000

# Entry-point honors $PORT (Cloud Run injects this — typically 8080).
# Migrate + Girl Beer repair run on deploy (migrate-only job), not on
# every container boot. HEIC JPG backfill still starts in the background.
CMD ["/code/scripts/entrypoint.sh"]
