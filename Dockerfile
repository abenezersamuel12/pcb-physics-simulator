# Minimal self-contained dual-arch (linux/arm64 + linux/amd64) --network none Docker image
# for blank-slate-pcb-simulator (ADR-007).
# Bundles:
#   - Python 3.12 + hash-pinned numerical/CAD wheels (numpy, scipy, scikit-fem, scikit-rf,
#     shapely, pydantic, pillow, pyyaml, gerbonara, pytest, ruff)
#   - AngusJohnson/Clipper2 2.0.1 native int64 C-ABI shared library (/opt/clipper2/libclipper2_nm.so)
#   - Gmsh 4.13.1 (pinned single-threaded deterministic 2D adaptive meshing)
#   - ngspice 44.2 (behavioral SPICE qualification)
#   - Official IBISCHK 7.2.1 (/usr/local/bin/ibischk7; native on amd64, qemu-x86_64 on arm64)
#   - poppler-utils (pdftotext for Method B2 datasheet page routing)

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base-py
ENV PYTHONDONTWRITEBYTECODE=1 \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    PYTHONHASHSEED=0 \
    HOME=/tmp

# --- Stage 1: Build exact integer-nm Clipper2 2.0.1 shared library ---
FROM base-py AS builder-clipper2
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl g++ \
    && rm -rf /var/lib/apt/lists/*
COPY native/clipper2_cabi.cpp /tmp/clipper2_cabi.cpp
RUN set -eu; \
    curl --fail --location --retry 3 \
      https://github.com/AngusJohnson/Clipper2/archive/refs/tags/Clipper2_2.0.1.tar.gz \
      -o /tmp/clipper2.tar.gz; \
    echo "2a3693aceab4aed3e39b743e038d87701acc53cf05ed7b2013aab3e0aec5287e  /tmp/clipper2.tar.gz" | sha256sum -c -; \
    mkdir -p /tmp/clipper2-src /opt/clipper2; \
    tar xzf /tmp/clipper2.tar.gz -C /tmp/clipper2-src --strip-components=1; \
    g++ -O2 -std=c++17 -fPIC -shared \
      -I/tmp/clipper2-src/CPP/Clipper2Lib/include \
      /tmp/clipper2-src/CPP/Clipper2Lib/src/clipper.engine.cpp \
      /tmp/clipper2-src/CPP/Clipper2Lib/src/clipper.offset.cpp \
      /tmp/clipper2-src/CPP/Clipper2Lib/src/clipper.rectclip.cpp \
      /tmp/clipper2_cabi.cpp \
      -o /opt/clipper2/libclipper2_nm.so; \
    cp /tmp/clipper2-src/LICENSE /opt/clipper2/LICENSE; \
    rm -rf /tmp/clipper2.tar.gz /tmp/clipper2-src /tmp/clipper2_cabi.cpp

# --- Stage 2: Fetch pinned official IBISCHK 7.2.1 binary ---
FROM base-py AS builder-ibischk
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    curl --fail --location --retry 3 \
      https://www.ibis.org/ibischk7/ibischk721_linux_ubuntu_64.zip \
      -o /tmp/ibischk7.zip; \
    echo "b0bdb7bea99624b446ed763a329b60d7d82249cc2f9e8f0a9897d0bcca5fac58  /tmp/ibischk7.zip" | sha256sum -c -; \
    mkdir -p /opt/ibischk/bin; \
    unzip -j /tmp/ibischk7.zip -d /opt/ibischk/bin; \
    chmod 755 /opt/ibischk/bin/ibischk7_64; \
    rm -f /tmp/ibischk7.zip

# --- Stage 3: Runtime self-contained --network none image ---
FROM base-py AS runtime
ENV DEBIAN_FRONTEND=noninteractive
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    extra_pkgs=""; \
    if [ "$arch" = "arm64" ]; then \
      extra_pkgs="qemu-user libc6-amd64-cross"; \
    fi; \
    apt-get update -qq; \
    apt-get install -y --no-install-recommends \
      ngspice=44.2+ds-1 \
      libgmsh4.13=4.13.1+ds1-6 \
      python3-gmsh=4.13.1+ds1-6 \
      poppler-utils \
      libblas3 liblapack3 libgfortran5 libgomp1 libatomic1 \
      libglu1-mesa libgl1 libxrender1 libxcursor1 libxft2 libxinerama1 \
      $extra_pkgs; \
    triplet="$(dpkg-architecture -qDEB_HOST_MULTIARCH 2>/dev/null || ( [ "$arch" = "arm64" ] && echo aarch64-linux-gnu || echo x86_64-linux-gnu ))"; \
    cp /usr/lib/python3/dist-packages/gmsh.py /usr/local/lib/python3.12/site-packages/gmsh.py; \
    ln -sf "/usr/lib/${triplet}/libgmsh.so.4.13" /usr/local/lib/python3.12/site-packages/libgmsh.so.4.13; \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder-clipper2 /opt/clipper2 /opt/clipper2
COPY --from=builder-ibischk /opt/ibischk /opt/ibischk

RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    if [ "$arch" = "amd64" ]; then \
      ln -sf /opt/ibischk/bin/ibischk7_64 /usr/local/bin/ibischk7; \
    else \
      printf '#!/bin/sh\nexec qemu-x86_64 -L /usr/x86_64-linux-gnu /opt/ibischk/bin/ibischk7_64 "$@"\n' > /usr/local/bin/ibischk7; \
      chmod 755 /usr/local/bin/ibischk7; \
    fi

ENV CLIPPER2_LIB_PATH=/opt/clipper2/libclipper2_nm.so \
    IBISCHK_BIN=/usr/local/bin/ibischk7

WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: -r requirements.lock && \
    printf 'gerbonara==1.6.3 --hash=sha256:fccf782acdc98e80e3a418b7ed57d35c4f6ac7a8bc5e5d3ddc48bdd870919be2\n' > /tmp/gerbonara.lock && \
    pip install --no-cache-dir --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: --no-deps -r /tmp/gerbonara.lock && \
    rm -f /tmp/gerbonara.lock

COPY pyproject.toml ./
COPY schemas/ schemas/
COPY src/ src/
COPY scripts/ scripts/
COPY architecture/ architecture/
COPY decisions/ decisions/
COPY PRODUCT.md HANDOFF.md PROGRESS.md ./

RUN pip install --no-index --no-deps --no-build-isolation . && \
    rm -rf /app/build /app/*.egg-info

# Verify all native libraries and tools work completely offline
RUN --network=none set -eu; \
    python3 -c 'import ctypes, gmsh, skfem, skrf, shapely, pydantic, gerbonara, PIL, yaml; lib = ctypes.CDLL("/opt/clipper2/libclipper2_nm.so"); assert hasattr(lib, "clipper2_boolean_polytree64"); print("OFFLINE_SELF_TEST_OK")'; \
    ngspice --version | head -n 2; \
    pdftotext -v 2>&1 | head -n 1; \
    ibischk7 2>&1 | head -n 3 || true; \
    python3 /app/scripts/ci_checks.py

WORKDIR /tmp
USER 65534:65534
CMD ["python3", "-c", "print('blank-slate-pcb-sim ready')"]
