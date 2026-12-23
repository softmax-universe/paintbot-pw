# syntax=docker/dockerfile:1
FROM python:3.12-slim AS compiler
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc g++ git curl ca-certificates xz-utils
RUN curl -fsSL https://github.com/nim-lang/nightlies/releases/download/2026-04-24-version-2-2-bfeb3146d1638b39f69007a4ae5a23e23ae4e5ef/nim-2.2.10-linux_x64.tar.xz | tar xJ -C /opt
ENV PATH=/opt/nim-2.2.10/bin:$PATH
WORKDIR /src
COPY coworld/dependencies.lock coworld/dependencies.lock
COPY coworld/tools/sync_dependencies.py coworld/tools/sync_dependencies.py
RUN python3 coworld/tools/sync_dependencies.py
ENV POLYWORLD_DEPS=/src/tmp/coworld/deps
COPY config.nims config.nims
COPY src src
COPY examples/paintbot examples/paintbot
RUN nim c -d:coworld -o:/out/paintbot examples/paintbot/paintbot.nim
# The library that runs Coglet seats (examples/paintbot/coglet_seat.nim loads it).
FROM python:3.12-slim AS coglet
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev git curl ca-certificates
RUN curl -fsSL https://static.rust-lang.org/rustup/rustup-init.sh | sh -s -- -y --profile minimal --default-toolchain none
ENV PATH=/root/.cargo/bin:$PATH
# Keep equal to the rev in coglet-starter/Cargo.toml.
ARG COGLET_REV=dfdabb617962e9cf87713be18f4fba70ac435147
WORKDIR /coglet
RUN git init -q && git fetch -q --depth 1 https://github.com/softmax-universe/coglet "$COGLET_REV" \
    && git checkout -q FETCH_HEAD \
    && cargo build --locked --release -p coglet-seat --lib \
    && install -D target/release/libcoglet_seat.so /out/libcoglet_seat.so
FROM python:3.12-slim
RUN pip install --no-cache-dir boto3==1.40.18
COPY --from=compiler /out/paintbot /usr/local/bin/paintbot
COPY --from=coglet /out/libcoglet_seat.so /usr/local/lib/libcoglet_seat.so
RUN ldconfig
COPY coworld/paintbot/runtime /runtime
EXPOSE 8080
ENTRYPOINT ["python", "/runtime/host.py"]
