FROM ghcr.io/denoland/deno:bin-2.9.7 AS deno
FROM python:3.12-slim-trixie AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    HOME=/home/clipfetch
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 clipfetch \
    && useradd --uid 10001 --gid 10001 --create-home clipfetch
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check \
    && deno --version && ffmpeg -version
COPY media.py worker.py server.py ./
COPY static ./static
USER 10001:10001
EXPOSE 10000
CMD ["python", "server.py"]
