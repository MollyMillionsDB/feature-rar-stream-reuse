# Build only with a reviewed base image digest and locally hash-verified assets.
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends fuse3 mount libstdc++6 passwd \
    && rm -rf /var/lib/apt/lists/* \
    && printf 'user_allow_other\n' > /etc/fuse.conf
# Docker numeric --user does not create passwd/group entries. libfuse's
# fusermount3 resolves the calling UID via NSS before mounting.
ARG READER_UID=1000
ARG READER_GID=1000
RUN test "$READER_UID" -gt 0 && test "$READER_GID" -gt 0 \
    && (getent group "$READER_GID" >/dev/null || groupadd --gid "$READER_GID" archive-reader) \
    && (getent passwd "$READER_UID" >/dev/null || useradd --uid "$READER_UID" --gid "$READER_GID" --no-create-home --shell /usr/sbin/nologin archive-reader) \
    && test "$(getent passwd "$READER_UID" | cut -d: -f4)" = "$READER_GID"
COPY wheelhouse/ /wheels/
COPY docs/rar-stream-reuse/integration/requirements-runtime.txt /requirements-runtime.txt
RUN python -m pip install --no-index --find-links=/wheels --require-hashes -r /requirements-runtime.txt \
    && rm -rf /wheels
COPY unrar /usr/local/bin/unrar
COPY unrar-license.txt /usr/local/share/doc/unrar/license.txt
COPY LICENSE /app/LICENSE
COPY ratarmount /app/ratarmount
COPY core/ratarmountcore /app/core/ratarmountcore
COPY docs/rar-stream-reuse/integration/ /app/docs/rar-stream-reuse/integration/
ENV PYTHONPATH=/app:/app/core PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp HOME=/tmp
WORKDIR /app
RUN python -m ratarmount --version && (unrar | head -n 2 | grep 'UNRAR 7.00')
ENTRYPOINT ["python", "/app/docs/rar-stream-reuse/integration/mount.py"]
CMD ["start"]
