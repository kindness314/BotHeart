ARG NAPCAT_IMAGE=docker.m.daocloud.io/mlikiowa/napcat-docker@sha256:02ddf329894887552bc6207a41e471bcf51ef0f04751804905aeb8cf1f737d4f
ARG SANDBOX_PYTHON_IMAGE=python:3.12-slim@sha256:12316debbfb86890f6b2d825820612741ba527ad5a44e3902759141d572bfe8f
ARG UV_IMAGE=ghcr.io/astral-sh/uv@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff

FROM ${SANDBOX_PYTHON_IMAGE} AS sandbox-rootfs
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY docker/install-debian-packages.sh /tmp/install-debian-packages.sh
RUN sh /tmp/install-debian-packages.sh fonts-noto-cjk && rm /tmp/install-debian-packages.sh
COPY docker/task-requirements.txt /tmp/task-requirements.txt
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL:-https://pypi.org/simple}" -r /tmp/task-requirements.txt \
    && rm /tmp/task-requirements.txt \
    && mkdir -p /etc/matplotlib \
    && printf 'font.sans-serif: Noto Sans CJK SC, DejaVu Sans\naxes.unicode_minus: False\n' > /etc/matplotlib/matplotlibrc
WORKDIR /app
COPY botheart/sandbox/runner.py /app/runner.py
CMD ["python", "/app/runner.py"]

FROM sandbox-rootfs AS sandbox-export
RUN tar --exclude='./proc/*' --exclude='./sys/*' --exclude='./dev/*' --exclude='./run/*' \
        --exclude='./tmp/*' --exclude='./sandbox-rootfs.tar' \
        -C / -cf /sandbox-rootfs.tar .

FROM ubuntu:22.04 AS ocr
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
    && mkdir -p /opt/ocr/bin /opt/ocr/lib /opt/ocr/share \
    && cp /usr/bin/tesseract /opt/ocr/bin/ \
    && cp -L $(ldd /usr/bin/tesseract | grep -oE '/[^ ]+\.so[^ ]*' | sort -u) /opt/ocr/lib/ \
    && cp -r /usr/share/tesseract-ocr/*/tessdata /opt/ocr/share/

FROM ${UV_IMAGE} AS uv
FROM ${NAPCAT_IMAGE} AS app
COPY --from=uv /uv /usr/local/bin/uv
ARG TARGETARCH
RUN test "$TARGETARCH" = amd64
COPY --from=ocr /opt/ocr /opt/botheart-ocr
RUN printf '%s\n' '#!/bin/sh' \
    'export TESSDATA_PREFIX=/opt/botheart-ocr/share/tessdata' \
    'exec /opt/botheart-ocr/lib/ld-linux-x86-64.so.2 --library-path /opt/botheart-ocr/lib /opt/botheart-ocr/bin/tesseract "$@"' \
    > /usr/local/bin/tesseract \
    && chmod 755 /usr/local/bin/tesseract \
    && tesseract --list-langs | grep -x chi_sim \
    && tesseract --list-langs | grep -x eng

ARG UV_PYTHON_INSTALL_MIRROR=https://github.com/astral-sh/python-build-standalone/releases/download
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN uv python install 3.12.15 && uv venv /opt/venv --python 3.12.15
COPY docker/app-requirements.txt /tmp/app-requirements.txt
RUN uv pip sync --python /opt/venv/bin/python --no-cache --default-index "$PIP_INDEX_URL" /tmp/app-requirements.txt \
    && rm /tmp/app-requirements.txt

ARG YSU_SDK_ARCHIVE_URL=https://codeload.github.com/Youwenqwq/ysu-sdk/tar.gz/ee07091873bad400a3de96b72cb4126400446318
RUN curl -fLSs --retry 3 "$YSU_SDK_ARCHIVE_URL" -o /tmp/ysu-sdk.tar.gz \
    && echo 'a7a8f158a527d98afeb98778b370539dfde5c531bd2d25270949902c1a94d468  /tmp/ysu-sdk.tar.gz' | sha256sum -c - \
    && uv pip install --offline --python /opt/venv/bin/python --no-deps --no-build-isolation /tmp/ysu-sdk.tar.gz \
    && rm /tmp/ysu-sdk.tar.gz

ARG QDRANT_MIRROR=https://github.com
RUN curl -fLSs --retry 3 "$QDRANT_MIRROR/qdrant/qdrant/releases/download/v1.19.1/qdrant-x86_64-unknown-linux-musl.tar.gz" -o /tmp/qdrant.tar.gz \
    && echo '70a40529e2ebe0a2787d574d3a2e28437cfe94f26f24fa419f6ac57b4ae817c9  /tmp/qdrant.tar.gz' | sha256sum -c - \
    && tar -xzf /tmp/qdrant.tar.gz -C /usr/local/bin qdrant \
    && rm /tmp/qdrant.tar.gz

ARG DOCKER_CE_MIRROR=https://download.docker.com/linux/static
RUN curl -fLSs --retry 3 "$DOCKER_CE_MIRROR/stable/x86_64/docker-27.5.1.tgz" -o /tmp/docker.tgz \
    && echo '4f798b3ee1e0140eab5bf30b0edc4e84f4cdb53255a429dc3bbae9524845d640  /tmp/docker.tgz' | sha256sum -c - \
    && tar -xzf /tmp/docker.tgz -C /usr/local/bin --strip-components=1 \
    && rm /tmp/docker.tgz

COPY --from=sandbox-export /sandbox-rootfs.tar /opt/sandbox-rootfs.tar
WORKDIR /app
COPY pyproject.toml ./
COPY botheart/ ./botheart/
COPY --chmod=755 docker/entrypoint.sh /app/docker/entrypoint.sh
RUN uv pip install --offline --python /opt/venv/bin/python --no-deps --no-build-isolation . \
    && uv pip check --python /opt/venv/bin/python \
    && test -x /opt/QQ/qq && test -s /app/NapCat.Shell.zip \
    && command -v Xvfb && command -v gosu && command -v ffmpeg \
    && command -v tesseract \
    && command -v qdrant && command -v dockerd

ENV TZ=Asia/Shanghai \
    BOTHEART_DOCKER=1 \
    BOTHEART_NAPCAT_WS_URL=ws://127.0.0.1:3001 \
    BOTHEART_QDRANT_URL=http://127.0.0.1:6333 \
    FASTEMBED_CACHE_PATH=/app/data/fastembed_cache \
    QDRANT__SERVICE__HOST=127.0.0.1 \
    QDRANT__STORAGE__STORAGE_PATH=/app/data/qdrant/storage
EXPOSE 8080
ENTRYPOINT ["/bin/bash", "/app/docker/entrypoint.sh"]
