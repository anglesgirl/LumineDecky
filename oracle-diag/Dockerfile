FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8080 DATA_DIR=/data
WORKDIR /app
RUN groupadd --system --gid 10001 receiver && useradd --system --uid 10001 --gid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin receiver \
    && mkdir -p /app /data && chown -R 10001:10001 /app /data
COPY --chown=0:0 server.py /app/server.py
COPY --chown=0:0 entrypoint.py /app/entrypoint.py
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/ready', timeout=2)"
ENTRYPOINT ["python", "/app/entrypoint.py"]
