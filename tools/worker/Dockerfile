# ReelDeal encode worker: python + FFmpeg 8.1 (BtbN static GPL build: NVENC, libx265, SVT-AV1, libvmaf, dovi_rpu).
# Why 8.1 and not 9.1 like the Windows PC: BtbN's 9.1 needs NVENC API 13.1 = NVIDIA driver 610+, and ubai runs
# 580 (checked 2026-12-15: 9.1 refuses hevc_nvenc, 8.1 works). With a 610+ driver, pass
#   --build-arg FFMPEG_URL=.../ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz
# Build from the repo root:  docker compose -f tools/worker/compose.yaml build
FROM python:3.12-slim

ARG FFMPEG_URL=https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && curl -fsSL "$FFMPEG_URL" -o /tmp/ff.tar.xz \
 && mkdir -p /opt/ffmpeg && tar -xJf /tmp/ff.tar.xz -C /opt/ffmpeg --strip-components=1 \
 && rm /tmp/ff.tar.xz && apt-get purge -y curl xz-utils && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
ENV PATH=/opt/ffmpeg/bin:$PATH

RUN pip install --no-cache-dir "fastapi>=0.115" "uvicorn>=0.32"
# Only the two modules the worker needs (it imports nothing else from the package).
COPY reeldeal/__init__.py reeldeal/worker.py /app/reeldeal/
WORKDIR /app

# NVENC lives in the host driver; the NVIDIA toolkit mounts it in when these capabilities are asked for.
ENV NVIDIA_DRIVER_CAPABILITIES=compute,video,utility \
    REELDEAL_WORKER_CONFIG=/config/worker.json \
    PYTHONUNBUFFERED=1
EXPOSE 8796
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8796/health',timeout=4)"
CMD ["python", "-m", "reeldeal.worker"]
