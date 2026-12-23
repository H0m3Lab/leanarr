# Leanarr - seed-aware library shrinker (by H0m3Lab)
# Builds the server image. Used by docker-compose.example.yml and by CI (build only).
# At run time it writes to /config (database), /work (temporary encodes) and the media folders, nothing under /app.
# Two helpers for the 4K mode are built from their official sources. A tag can be moved, so the commit behind it is checked too:
#   vmaf      (Netflix) - picture-quality meter: a 4K result is kept only if it scores high enough
#   dovi_tool (quietvoid) - keeps Dolby Vision metadata across a re-encode
# --- Build stage: vmaf (static, so only the program and the 4K model are copied over) ---
FROM debian:trixie-slim AS vmaf
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git build-essential meson ninja-build nasm xxd \
 && git clone --depth 1 --branch v3.2.1 https://github.com/Netflix/vmaf /src \
 && test "$(git -C /src rev-parse HEAD)" = f85a853692a8c730d0270cd733c8bb30b5b93b7c \
 && cd /src/libvmaf \
 && meson setup build --buildtype release -Ddefault_library=static -Dbuilt_in_models=true \
      -Denable_tests=false -Denable_docs=false \
 && ninja -C build \
 && install -D build/tools/vmaf /out/vmaf \
 && install -D -m 644 /src/model/vmaf_4k_v0.6.1.json /out/vmaf_4k_v0.6.1.json

# --- Build stage: dovi_tool ---
FROM rust:1-slim-trixie AS dovi
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git pkg-config libfontconfig-dev \
 && git clone --depth 1 --branch 2.3.4 https://github.com/quietvoid/dovi_tool /src \
 && test "$(git -C /src rev-parse HEAD)" = 614c816b6446dcd1dbaf433403d499a6026fbb5a \
 && cd /src && cargo build --release --locked \
 && install -D target/release/dovi_tool /out/dovi_tool

# --- The image that runs: Python (standard library only), ffmpeg, mkvtoolnix and the two helpers ---
# libfontconfig1 is needed by dovi_tool.
FROM python:3.12-slim-trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix libfontconfig1 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=vmaf /out/vmaf /usr/local/bin/vmaf
COPY --from=vmaf /out/vmaf_4k_v0.6.1.json /opt/vmaf/vmaf_4k_v0.6.1.json
COPY --from=dovi /out/dovi_tool /usr/local/bin/dovi_tool
WORKDIR /app
# the worker program and the Windows installer are only here to be offered at /download/*
COPY leanarr.py leanarr_worker.py Setup-LeanarrWorker.ps1 /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
# No USER line: without `user:` in the compose file it runs as root. The example sets the media apps' user, so new files
# keep the right owner.
EXPOSE 8282
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["python3", "-c", "import os,http.client as h; c=h.HTTPConnection('127.0.0.1', int(os.environ.get('LEANARR_PORT', '8282')), timeout=8); c.request('GET', '/health'); r=c.getresponse(); r.read(); c.close(); raise SystemExit(r.status != 200)"]
ENTRYPOINT ["python3", "/app/leanarr.py"]
