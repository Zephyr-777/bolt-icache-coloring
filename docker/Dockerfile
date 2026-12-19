FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      python3 ca-certificates libstdc++6 zlib1g libzstd1 diffutils libc6-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /opt/bolt-icache-coloring

# Copy patched llvm-bolt binary (LLVM mainline d7d073ce6c46), merge-fdata, and runtime libraries
COPY bin/llvm-bolt /usr/local/bin/llvm-bolt
COPY bin/merge-fdata /usr/local/bin/merge-fdata
RUN ln -sf /usr/local/bin/llvm-bolt /usr/local/bin/perf2bolt
COPY lib/ /usr/local/lib/

# Copy prebuilt -Wl,-q workloads (all 8), LBR profiles + SHA-256 manifests,
# workload inputs, Clang resource headers, unified scripts, and patch
COPY workloads/ /opt/bolt-icache-coloring/workloads/
COPY profiles/ /opt/bolt-icache-coloring/profiles/
COPY inputs/ /opt/bolt-icache-coloring/inputs/
COPY clang-resource/ /opt/bolt-icache-coloring/clang-resource/
COPY benchmarks/ /opt/bolt-icache-coloring/benchmarks/
COPY scripts/ /opt/bolt-icache-coloring/scripts/
COPY patch/ /opt/bolt-icache-coloring/patch/

RUN chmod +x /opt/bolt-icache-coloring/scripts/*.sh /opt/bolt-icache-coloring/scripts/*.py

ENV P3=/opt/bolt-icache-coloring \
    WL=/opt/bolt-icache-coloring/workloads \
    PROF=/opt/bolt-icache-coloring/profiles \
    CORPUS=/opt/bolt-icache-coloring/inputs/corpus.bin \
    CLANG_INPUT=/opt/bolt-icache-coloring/inputs/sqlite3.c \
    CLANG_RES_DIR=/opt/bolt-icache-coloring/clang-resource \
    PYTHONDONTWRITEBYTECODE=1 \
    LC_ALL=C

ENTRYPOINT ["/opt/bolt-icache-coloring/scripts/docker-reproduce.sh"]
