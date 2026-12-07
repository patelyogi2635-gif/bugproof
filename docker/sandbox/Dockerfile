FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_BIN_DIR=/opt/python/bin \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_PROGRESS=1 \
    UV_CACHE_DIR=/work/.uv-cache \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/work/home \
    LANG=C.UTF-8

COPY tools.lock scanners.lock /opt/bugproof/
COPY bandit.ini /opt/bugproof/bandit.ini

RUN UV_PYTHON_DOWNLOADS=automatic UV_CACHE_DIR=/tmp/uv-cache uv python install 3.12 3.13 \
 && for version in 3.12 3.13; do \
      UV_CACHE_DIR=/tmp/uv-cache uv pip install --python "$(uv python find "$version")" --system \
        --break-system-packages --require-hashes --compile-bytecode -r /opt/bugproof/tools.lock; \
    done \
 && UV_CACHE_DIR=/tmp/uv-cache uv venv --python 3.13 /opt/scanners \
 && UV_CACHE_DIR=/tmp/uv-cache uv pip install --python /opt/scanners/bin/python \
      --require-hashes --compile-bytecode -r /opt/bugproof/scanners.lock \
 && cp /opt/bugproof/bandit.ini /opt/scanners/bandit.ini \
 && rm -rf /tmp/uv-cache \
 && groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /work/home --shell /usr/sbin/nologin sandbox \
 && groupadd --gid 10002 keeper \
 && useradd --uid 10002 --gid 10002 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin keeper \
 && touch /opt/bugproof/SANDBOX \
 && chmod -R a+rX,go-w /opt/python /opt/bugproof /opt/scanners

LABEL bugproof.pythons="3.12,3.13" \
      bugproof.image_version="2"

USER 10002:10002
WORKDIR /work
CMD ["sleep", "infinity"]
