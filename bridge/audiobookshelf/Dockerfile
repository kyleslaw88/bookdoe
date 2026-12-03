FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BRIDGE_DATA_DIR=/data \
    BRIDGE_HOST=0.0.0.0 \
    BRIDGE_PORT=13378

# ffprobe measures the durations bookdoe does not have; tini reaps the ffprobe children.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 bridge && useradd -u 1000 -g 1000 -d /app -s /usr/sbin/nologin bridge

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bridge_abs ./bridge_abs
RUN mkdir -p /data && chown bridge:bridge /data

# The data directory holds the signing key (login tokens are derived from it), the open sessions and the
# measured durations. Mount it, or tokens change on every container re-create and Music Assistant must be re-set up.
USER bridge
VOLUME ["/data"]
EXPOSE 13378
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthcheck' % os.environ.get('BRIDGE_PORT','13378'), timeout=3)" || exit 1
ENTRYPOINT ["/usr/bin/tini","--"]
CMD ["python","-m","bridge_abs"]
