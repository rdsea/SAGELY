# mavlink-router for gcs_router (doc/20261130-plan-ground-services.md, section 5.2).
# The ground project of ./swarmctl generate builds it (docker compose up --build).
# Upstream: https://github.com/mavlink-router/mavlink-router
FROM debian:bookworm-slim AS build
RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates git meson ninja-build pkg-config gcc g++ \
  && rm -rf /var/lib/apt/lists/*
ARG MAVLINK_ROUTER_REF=v4
RUN git clone --depth 1 --branch "${MAVLINK_ROUTER_REF}" \
    --recurse-submodules --shallow-submodules \
    https://github.com/mavlink-router/mavlink-router.git /src
WORKDIR /src
# The unit-file folder is required when systemd is not installed; it is unused.
RUN meson setup build . -Dsystemdsystemunitdir=/usr/lib/systemd/system \
  && ninja -C build \
  && DESTDIR=/out ninja -C build install

FROM debian:bookworm-slim
COPY --from=build /out/usr/bin/mavlink-routerd /usr/bin/mavlink-routerd
ENTRYPOINT ["mavlink-routerd"]
CMD ["-c", "/etc/mavlink-router/main.conf"]
