# syntax=docker/dockerfile:1
FROM python:3.12-slim AS source-wheel
ARG SOURCE_COMMIT=
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --prefer-binary build setuptools wheel
COPY pyproject.toml MANIFEST.in ./
COPY mino_nexus/ ./mino_nexus/
COPY scripts/prepare_build.py ./scripts/prepare_build.py
RUN SOURCE_COMMIT="$SOURCE_COMMIT" python scripts/prepare_build.py \
 && python -m build --wheel --no-isolation --outdir /wheels

FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MINO_NEXUS_MODE=production \
    MINO_NEXUS_DATA_DIR=/data \
    MINO_NEXUS_MDNS=0

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && useradd --uid 10001 --create-home nexus \
 && mkdir -p /data \
 && chown nexus:nexus /data

RUN --mount=type=bind,source=pyproject.toml,target=/tmp/pyproject.toml \
    --mount=type=cache,target=/root/.cache/pip \
    python -c 'import pathlib, tomllib; deps = tomllib.loads(pathlib.Path("/tmp/pyproject.toml").read_text())["project"]["dependencies"]; pathlib.Path("/tmp/requirements.txt").write_text("\n".join(deps) + "\n")' \
 && python -m pip install --prefer-binary -r /tmp/requirements.txt \
 && rm -f /tmp/requirements.txt

RUN --mount=type=bind,from=source-wheel,source=/wheels,target=/tmp/wheels \
    python -m pip install --no-cache-dir --no-deps /tmp/wheels/*.whl

WORKDIR /home/nexus
USER 10001:10001
EXPOSE 50104
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 CMD ["python", "-c", "import json,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:50104/health', timeout=4); assert r.status == 200 and json.load(r)['ok']"]
ENTRYPOINT ["mino-nexus"]
CMD ["--prod", "--host", "0.0.0.0", "--port", "50104", "--data-dir", "/data", "--no-mdns"]
