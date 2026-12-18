# syntax=docker/dockerfile:1
FROM python:3.13-slim-trixie

# ffmpeg (Debian build includes libass, zimg, libwebp, libx264, VAAPI), gosu for PUID/PGID drop,
# intel-media-va-driver for GPU decode/scale on Intel Arc / recent iGPUs (pass /dev/dri to use it).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fontconfig gosu tini intel-media-va-driver \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . && rm -rf /root/.cache

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENV CONFIG_DIR=/config \
    CACHE_DIR=/cache \
    TMP_DIR=/tmp/quotegifr \
    PUID=99 \
    PGID=100 \
    PYTHONUNBUFFERED=1 \
    LIBVA_DRIVER_NAME=iHD

VOLUME ["/config", "/cache"]
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "--factory", "quotegifr.main:app", "--host", "0.0.0.0", "--port", "8080", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
