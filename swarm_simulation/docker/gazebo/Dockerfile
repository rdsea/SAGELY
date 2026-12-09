# Gazebo only, for the GPU machine, on amd64 or arm64: gazebo.sh's default
# image. The drones keep the drone image (amd64 only).
#
# What it holds:
# - Gazebo Harmonic, installed as PX4's Tools/setup/ubuntu.sh installs it;
# - PX4's models and worlds, copied from the drone image, so that Gazebo
#   spawns the same x500 that the drones' PX4 expects (design sketch R3);
# - Mesa's GL and EGL drivers, for /dev/dri (AMD, Intel) and the CPU.
# Not PX4's own Gazebo plugins: drones_world lists its systems, so Gazebo
# loads none from server.config, where those plugins are named.
#
# Build both architectures, from swarm_simulation/ (again after a new drone
# image: add --build-arg DRONE_IMAGE=...):
#   docker buildx build --builder multi --platform linux/amd64,linux/arm64 \
#     -t hongtringuyen/sagely-gazebo:harmonic --push docker/gazebo

ARG DRONE_IMAGE=hongtringuyen/client_drone_ros2_px4:secassured_poc

# The drone image exists for amd64 only; its model files suit any CPU.
FROM --platform=linux/amd64 ${DRONE_IMAGE} AS drone

FROM ubuntu:24.04
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
  && apt-get install -y --no-install-recommends ca-certificates wget \
  && wget -q https://packages.osrfoundation.org/gazebo.gpg \
    -O /usr/share/keyrings/pkgs-osrf-archive-keyring.gpg \
  && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/pkgs-osrf-archive-keyring.gpg] http://packages.osrfoundation.org/gazebo/ubuntu-stable noble main" \
    > /etc/apt/sources.list.d/gazebo-stable.list \
  && apt-get update \
  && apt-get install -y --no-install-recommends \
    gz-harmonic libegl-mesa0 libgl1-mesa-dri libglx-mesa0 \
  && rm -rf /var/lib/apt/lists/*

COPY --from=drone /root/PX4-Autopilot/Tools/simulation/gz /root/PX4-Autopilot/Tools/simulation/gz
