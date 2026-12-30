# Self-contained dual-arch (linux/arm64 + linux/amd64) --network none Docker image
# for blank-slate-pcb-simulator (ADR-007, ADR-009).
# Targets:
#   --target m1 : Milestone 1 lightweight core (Clipper2 2.0.1, Gmsh 4.13.1, ngspice 44.2, IBISCHK 7.2.1, pdftotext)
#   --target m2 : Full Milestone 2 multiphysics (adds ElmerSolver 26.1, openEMS 0.0.35 + nf2ff, Palace 0.20.0)

#   --target ci : repository checks with the tracked manifest only
#   docker build --target ci -t blank-slate-pcb-sim:ci .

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
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean && \
    apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl g++ \
    && rm -rf /var/lib/apt/lists/*
COPY native/clipper2_cabi.cpp /tmp/clipper2_cabi.cpp
RUN set -eu; \
    curl --fail --location --http1.1 --retry 5 --retry-all-errors \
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
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean && \
    apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    curl --fail --location --http1.1 --retry 5 --retry-all-errors \
      https://www.ibis.org/ibischk7/ibischk721_linux_ubuntu_64.zip \
      -o /tmp/ibischk7.zip; \
    echo "b0bdb7bea99624b446ed763a329b60d7d82249cc2f9e8f0a9897d0bcca5fac58  /tmp/ibischk7.zip" | sha256sum -c -; \
    mkdir -p /opt/ibischk/bin; \
    unzip -j /tmp/ibischk7.zip -d /opt/ibischk/bin; \
    chmod 755 /opt/ibischk/bin/ibischk7_64; \
    rm -f /tmp/ibischk7.zip

# --- Stage 3: Build pinned ElmerSolver (CHOLMOD + SPQR + FlowSolve/HeatSolve/StatCurrentSolve) ---
FROM base-py AS builder-elmer
ENV DEBIAN_FRONTEND=noninteractive
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean && \
    apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl build-essential gfortran cmake ninja-build \
      libblas-dev liblapack-dev libsuitesparse-dev \
    && rm -rf /var/lib/apt/lists/*
ARG ELMER_BUILD_JOBS=4
RUN set -eu; \
    curl --fail --location --http1.1 --retry 5 --retry-all-errors \
      https://codeload.github.com/ElmerCSC/elmerfem/tar.gz/5a8de867068be0568f09af40fb90fee300dfbede \
      -o /tmp/elmer.tar.gz; \
    echo "454bfa6aa1be42ade194a633d4269381e9ab94e959869818dea268c55970fd09  /tmp/elmer.tar.gz" | sha256sum -c -; \
    mkdir /opt/elmer-source; \
    tar xzf /tmp/elmer.tar.gz -C /opt/elmer-source --strip-components=1; \
    rm -f /tmp/elmer.tar.gz; \
    modules="FlowSolve;HeatSolve;HeatSolveVec;FluxSolver;SaveData;ResultOutputSolve"; \
    if [ -f /opt/elmer-source/fem/src/modules/StatCurrentSolve.F90 ]; then \
      modules="${modules};StatCurrentSolve"; \
    fi; \
    cmake -S /opt/elmer-source -B /tmp/build -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_INSTALL_PREFIX=/opt/elmer \
      -DWITH_MPI=OFF -DWITH_OpenMP=ON -DWITH_ELMERGUI=OFF -DWITH_ELMERPOST=OFF \
      -DWITH_CHOLMOD=ON -DCHOLMOD_INCLUDE_DIR=/usr/include/suitesparse \
      -DCHOLMOD_LIBRARY=/usr/lib/$(gcc -dumpmachine)/libcholmod.so \
      -DSPQR_LIBRARY=/usr/lib/$(gcc -dumpmachine)/libspqr.so \
      "-DINCLUDE_ELMER_MODULES=${modules}" -DBUILD_TESTING=OFF -DHAVE_QP=OFF; \
    cmake --build /tmp/build --parallel "${ELMER_BUILD_JOBS}"; \
    cmake --install /tmp/build; \
    mkdir -p /opt/elmer/share/doc/elmer; \
    cp -f /opt/elmer-source/LICENSE* /opt/elmer-source/COPYING* /opt/elmer/share/doc/elmer/ 2>/dev/null || true; \
    rm -rf /tmp/build /opt/elmer-source

# --- Stage 4: Multi-arch isolated Bookworm openEMS 0.0.35 + nf2ff closure ---
FROM base-py AS builder-openems
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      arm64) \
        triplet="aarch64-linux-gnu"; \
        loader="lib/aarch64-linux-gnu/ld-linux-aarch64.so.1"; \
        openems_sha="4657d4fa5c241db99b3b9648d9385c0397164548acb773427c1d4b71d89e03bd" ;; \
      amd64) \
        triplet="x86_64-linux-gnu"; \
        loader="lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"; \
        openems_sha="b5b150ffdd3e9969b1145c82c9e547ca636c93891703f66e6eb945787e58ce95" ;; \
      *) echo "Unsupported architecture for openEMS: $arch" >&2; exit 1 ;; \
    esac; \
    work=/tmp/ems-build; \
    mkdir -p "$work/debs/partial" "$work/lists/partial" "$work/root" /opt/openems/bin /opt/openems/share/doc; \
    echo "deb https://deb.debian.org/debian bookworm main" > "$work/bookworm.list"; \
    : > "$work/empty"; \
    apt_b() { \
      apt-get \
        -o Dir::Etc::sourcelist="$work/bookworm.list" \
        -o Dir::Etc::sourceparts=- \
        -o Dir::State::status="$work/empty" \
        -o Acquire::Languages=none \
        -o Dir::Cache::archives="$work/debs" \
        -o Dir::State::lists="$work/lists" \
        "$@"; \
    }; \
    apt_b update -qq; \
    apt_b -y --download-only --no-install-recommends install \
      openems=0.0.35+git20190103.6a75e98+dfsg.1-3.2; \
    echo "${openems_sha}  $work/debs/openems_0.0.35+git20190103.6a75e98+dfsg.1-3.2_${arch}.deb" | sha256sum -c -; \
    for deb in "$work"/debs/*.deb; do dpkg-deb -x "$deb" "$work/root"; done; \
    cd "$work/root"; \
    libs="lib/${triplet}:usr/lib/${triplet}:usr/lib/${triplet}/blas:usr/lib/${triplet}/lapack:usr/lib/${triplet}/openmpi/lib"; \
    "$loader" --library-path "$libs" --list usr/bin/openEMS > "$work/deps-ems"; \
    "$loader" --library-path "$libs" --list usr/bin/nf2ff > "$work/deps-nf"; \
    if grep -q "not found" "$work/deps-ems" "$work/deps-nf"; then \
      grep "not found" "$work/deps-ems" "$work/deps-nf" >&2; \
      exit 1; \
    fi; \
    awk '/=>/ {print $3}' "$work/deps-ems" "$work/deps-nf" | sort -u | sed 's|^/||' > "$work/include"; \
    tar chf - "$loader" usr/bin/openEMS usr/bin/nf2ff -T "$work/include" | tar xf - -C /opt/openems; \
    printf '#!/bin/sh\nr=/opt/openems\nexec "$r/%s" --library-path "$r/lib/%s:$r/usr/lib/%s:$r/usr/lib/%s/blas:$r/usr/lib/%s/lapack:$r/usr/lib/%s/openmpi/lib" "$r/usr/bin/openEMS" "$@"\n' \
      "$loader" "$triplet" "$triplet" "$triplet" "$triplet" "$triplet" > /opt/openems/bin/openEMS; \
    sed 's|/usr/bin/openEMS|/usr/bin/nf2ff|' /opt/openems/bin/openEMS > /opt/openems/bin/nf2ff; \
    chmod -R a+rX /opt/openems; \
    chmod 755 /opt/openems/bin/openEMS /opt/openems/bin/nf2ff; \
    rm -rf "$work" /var/lib/apt/lists/* /var/cache/apt/archives/*

# --- Stage 5: Shared M1 runtime base ---
FROM base-py AS runtime-base
ENV DEBIAN_FRONTEND=noninteractive
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    set -eu; \
    if [ -f /etc/apt/apt.conf.d/docker-clean ]; then \
      mv /etc/apt/apt.conf.d/docker-clean /tmp/docker-clean; \
    fi; \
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
      libsuitesparse-dev \
      libblas3 liblapack3 libgfortran5 libgomp1 libatomic1 \
      libglu1-mesa libgl1 libxrender1 libxcursor1 libxft2 libxinerama1 \
      $extra_pkgs; \
    triplet="$(dpkg-architecture -qDEB_HOST_MULTIARCH 2>/dev/null || ( [ "$arch" = "arm64" ] && echo aarch64-linux-gnu || echo x86_64-linux-gnu ))"; \
    cp /usr/lib/python3/dist-packages/gmsh.py /usr/local/lib/python3.12/site-packages/gmsh.py; \
    ln -sf "/usr/lib/${triplet}/libgmsh.so.4.13" /usr/local/lib/python3.12/site-packages/libgmsh.so.4.13; \
    if [ -f /tmp/docker-clean ]; then mv /tmp/docker-clean /etc/apt/apt.conf.d/; fi; \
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
# HOME is /tmp, so point pip explicitly at the build-only cache.
COPY requirements.runtime.lock requirements.nodeps.lock ./
RUN --mount=type=cache,target=/root/.cache/pip \
    export PIP_CACHE_DIR=/root/.cache/pip && \
    pip install --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: -r requirements.runtime.lock && \
    pip install --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: --no-deps -r requirements.nodeps.lock

# --- Target m1: Lightweight Milestone 1 image ---
FROM runtime-base AS m1
COPY pyproject.toml ./
COPY schemas/ schemas/
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/pip \
    export PIP_CACHE_DIR=/root/.cache/pip && \
    pip install --no-index --no-deps --no-build-isolation . && rm -rf /app/build /app/*.egg-info
RUN --network=none set -eu; \
    python3 -c 'import ctypes, gmsh, skfem, skrf, shapely, pydantic, gerbonara, PIL, yaml; lib = ctypes.CDLL("/opt/clipper2/libclipper2_nm.so"); assert hasattr(lib, "clipper2_boolean_polytree64"); print("M1_OFFLINE_SELF_TEST_OK")'; \
    ngspice --version | head -n 2; \
    pdftotext -v 2>&1 | head -n 1; \
    ibischk7 2>&1 | head -n 3 || true
WORKDIR /tmp
USER 65534:65534
CMD ["python3", "-c", "print('blank-slate-pcb-sim m1 ready')"]

#   docker build --target m2 -t blank-slate-pcb-sim:m4 .
# --- Target m2: Full Milestone 2 multiphysics offline image ---
FROM runtime-base AS m2
COPY requirements.full.lock ./
RUN --mount=type=cache,target=/root/.cache/pip \
    export PIP_CACHE_DIR=/root/.cache/pip && \
    pip install --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: --no-deps -r requirements.full.lock
COPY --from=builder-elmer /opt/elmer /opt/elmer
COPY --from=builder-openems /opt/openems /opt/openems
RUN ln -sf /opt/elmer/bin/ElmerSolver /usr/local/bin/ElmerSolver && \
    if [ -x /opt/elmer/bin/ViewFactors ]; then ln -sf /opt/elmer/bin/ViewFactors /usr/local/bin/ViewFactors; fi && \
    ln -sf /opt/openems/bin/openEMS /usr/local/bin/openEMS && \
    ln -sf /opt/openems/bin/nf2ff /usr/local/bin/nf2ff
ENV PATH=/opt/elmer/bin:$PATH \
    ELMER_HOME=/opt/elmer \
    LD_LIBRARY_PATH=/opt/elmer/lib/elmersolver
COPY pyproject.toml ./
COPY schemas/ schemas/
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/pip \
    export PIP_CACHE_DIR=/root/.cache/pip && \
    pip install --no-index --no-deps --no-build-isolation . && rm -rf /app/build /app/*.egg-info
RUN --network=none set -eu; \
    python3 -c 'import ctypes, gmsh, skfem, skrf, shapely, pydantic, gerbonara, PIL, yaml, h5py, palace_solver; lib = ctypes.CDLL("/opt/clipper2/libclipper2_nm.so"); assert hasattr(lib, "clipper2_boolean_polytree64"); print("M2_OFFLINE_SELF_TEST_OK")'; \
    test -f /opt/elmer/share/elmersolver/lib/FlowSolve.so; \
    test -x /opt/elmer/bin/ViewFactors; \
    command -v ViewFactors; \
    palace_bin="$(python3 -c 'from palace_solver import binary_path; print(binary_path())')"; \
    for b in /opt/elmer/bin/ElmerSolver "$palace_bin" /usr/bin/ngspice; do \
      out="$(ldd "$b")"; \
      if printf '%s\n' "$out" | grep -q "not found"; then printf '%s\n' "$out" >&2; exit 1; fi; \
    done; \
    /opt/openems/bin/openEMS 2>&1 | grep -q "openEMS"; \
    /opt/openems/bin/nf2ff 2>&1 | grep -q "nf2ff"; \
    "$palace_bin" --help >/dev/null 2>&1 || [ "$?" -lt 126 ]
WORKDIR /tmp
USER 65534:65534
CMD ["python3", "-c", "print('blank-slate-pcb-sim m2 ready')"]

# --- CI only. Keep tests, documentation, development tools and data out of physics images. ---
FROM m2 AS ci
USER root
WORKDIR /app
COPY requirements.dev.lock ./
RUN --mount=type=cache,target=/root/.cache/pip \
    export PIP_CACHE_DIR=/root/.cache/pip && \
    pip install --default-timeout=120 --retries=5 --require-hashes --only-binary=:all: -r requirements.dev.lock
COPY scripts/ scripts/
COPY architecture/ architecture/
COPY decisions/ decisions/
COPY tests/ tests/
COPY .githooks/ .githooks/
COPY PRODUCT.md HANDOFF.md PROGRESS.md ./
COPY pcb-data/manifest.json pcb-data/manifest.json
USER 65534:65534
RUN --network=none ruff check --no-cache . && python3 /app/scripts/ci_checks.py
