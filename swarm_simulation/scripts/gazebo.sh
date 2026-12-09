#!/usr/bin/env bash
# Gazebo's server in a container, from the Gazebo image: Gazebo Harmonic with
# the drone image's PX4 models, for amd64 and arm64 (swarm_simulation/docker/
# gazebo), so that Gazebo and PX4 match (design sketch R3, D7). Run it on the
# GPU machine, after networks.sh. `swarmctl generate` copies it into its build
# folder; the build's README.md gives the flags.
set -euo pipefail

image=hongtringuyen/sagely-gazebo:harmonic # generate.py GAZEBO_IMAGE
world=drones_world
ip=10.42.255.1 # Gazebo's address on sim_net (allocate.py)
partition=relay # the drones' GZ_PARTITION (generate.py)
gpu=auto
gui=0
stop=0
sim_home=${SIMULATION_GAZEBO:-$HOME/.simulation-gazebo}
cache=${XDG_CACHE_HOME:-$HOME/.cache}/sagely-gazebo
px4=/root/PX4-Autopilot

usage() {
  cat <<'EOF'
Usage: gazebo.sh [--world NAME] [--ip ADDRESS] [--gpu auto|dri|nvidia|none]
                 [--image IMAGE] [--gui]
       gazebo.sh --stop

Starts the container `gazebo` and waits until its world runs.
  --world NAME   ~/.simulation-gazebo/worlds/NAME.sdf (default drones_world)
  --ip ADDRESS   Gazebo's address on sim_net (default 10.42.255.1)
  --gpu          auto: NVIDIA's Docker runtime, else /dev/dri (AMD, Intel),
                 else none: the CPU renders, slowly (default auto)
  --gui          also open Gazebo's window (container gazebo-gui, X11); with
                 the server running already, open only the window
  --stop         stop the server and the window

sim_net decides the network. An overlay (D13): the container joins sim_net at
ADDRESS. A bridge: the container shares this host's network, where the host
is ADDRESS on sim_net.
EOF
}

while [ $# -gt 0 ]; do
  case $1 in
  --world | --ip | --gpu | --image)
    if [ $# -lt 2 ]; then
      echo "error: $1 needs a value" >&2
      exit 2
    fi
    case $1 in
    --world) world=$2 ;;
    --ip) ip=$2 ;;
    --gpu) gpu=$2 ;;
    --image) image=$2 ;;
    esac
    shift 2
    ;;
  --gui) gui=1 && shift ;;
  --stop) stop=1 && shift ;;
  -h | --help) usage && exit 0 ;;
  *)
    echo "error: unknown argument $1" >&2
    usage >&2
    exit 2
    ;;
  esac
done

exists() { docker container inspect "$1" >/dev/null 2>&1; }

if [ "$gui" = 1 ] && [ -z "${DISPLAY:-}" ]; then
  echo "error: --gui, but no DISPLAY: run it in this host's desktop session" >&2
  exit 2
fi

if [ "$stop" = 1 ]; then
  for name in gazebo-gui gazebo; do
    if exists "$name"; then
      docker rm -f "$name" >/dev/null
      echo "$name: stopped"
    fi
  done
  exit 0
fi

# The GPU. Gazebo needs one only to render cameras (and the window).
why="--gpu none"
if [ "$gpu" = auto ]; then
  runtimes=$(docker info -f '{{range $name, $runtime := .Runtimes}}{{$name}} {{end}}')
  if [[ " $runtimes " == *" nvidia "* ]]; then
    gpu=nvidia
  elif [ -e /dev/dri ]; then
    gpu=dri
  else
    gpu=none
    why="no GPU found (no /dev/dri, no NVIDIA runtime)"
  fi
fi
case $gpu in
# NVIDIA's runtime, not --gpus: a Jetson (the toolkit's csv mode) refuses --gpus.
nvidia) gpu_flags=(--runtime nvidia -e NVIDIA_VISIBLE_DEVICES=all -e NVIDIA_DRIVER_CAPABILITIES=all) ;;
dri)
  if [ ! -e /dev/dri ]; then
    echo "error: --gpu dri, but this host has no /dev/dri" >&2
    exit 2
  fi
  gpu_flags=(--device /dev/dri)
  ;;
none)
  gpu_flags=()
  echo "gazebo: $why: the CPU renders, slowly"
  ;;
*)
  echo "error: --gpu is auto, dri, nvidia or none, not $gpu" >&2
  exit 2
  ;;
esac

# What both containers read: the world, the models, PX4's systems.
mounts=(-v "$sim_home:/sim:ro" -v "$cache:/sagely/worlds:ro")
env=(
  -e "GZ_PARTITION=$partition"
  # The fixed world first, then PX4's models (they match its build), then the
  # models that PX4's simulation-gazebo script downloaded.
  -e "GZ_SIM_RESOURCE_PATH=/sagely/worlds:$px4/Tools/simulation/gz/models:$px4/Tools/simulation/gz/worlds:/sim/models:/sim/worlds"
  -e "GZ_SIM_SERVER_CONFIG_PATH=/sim/server.config"
  -e "GZ_SIM_SYSTEM_PLUGIN_PATH=$px4/build/px4_sitl_default/src/modules/simulation/gz_plugins"
)

start_window() {
  # The window takes the server's address: they share one network.
  server=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' gazebo | sed -n 's/^GZ_IP=//p')
  if command -v xhost >/dev/null; then
    xhost +SI:localuser:root >/dev/null # the container's root may draw
  fi
  if exists gazebo-gui; then
    docker rm -f gazebo-gui >/dev/null
  fi
  docker run -d --name gazebo-gui --network container:gazebo "${gpu_flags[@]}" \
    -e "GZ_IP=$server" "${env[@]}" "${mounts[@]}" -e DISPLAY -e QT_X11_NO_MITSHM=1 \
    -v /tmp/.X11-unix:/tmp/.X11-unix:ro \
    --entrypoint gz "$image" sim -v 3 -g >/dev/null
  echo "gazebo-gui: started; close the window, or: $0 --stop"
}

if exists gazebo; then
  if [ "$gui" = 1 ]; then
    start_window
    exit 0
  fi
  echo "error: the container gazebo exists already; stop it first: $0 --stop" >&2
  exit 1
fi

# sim_net. A swarm worker sees an overlay only once a container uses it.
driver=$(docker network inspect -f '{{.Driver}}' sim_net 2>/dev/null || true)
if [ -z "$driver" ] && [ "$(docker info -f '{{.Swarm.LocalNodeState}}')" = active ]; then
  driver=overlay
fi
case $driver in
overlay) network=(--network sim_net --ip "$ip") ;;
bridge)
  gateway=$(docker network inspect -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}' sim_net)
  if [ "$gateway" != "$ip" ]; then
    echo "error: this host is $gateway on the sim_net bridge, not $ip" >&2
    exit 1
  fi
  network=(--network host)
  ;;
*)
  echo "error: no sim_net on this host: run networks.sh first (README.md, step 1)" >&2
  exit 1
  ;;
esac

# The world. It must list no systems, or all that PX4 needs: a world with a
# list gets nothing from server.config, so drones_world.sdf has no
# Magnetometer, and PX4 then has no compass (design sketch R4). A copy gets it.
source=$sim_home/worlds/$world.sdf
if [ ! -f "$source" ]; then
  echo "error: no world $source; copy it from the workstation (design sketch R4)" >&2
  exit 2
fi
mkdir -p "$cache"
if grep -q 'gz-sim-physics-system' "$source" && ! grep -q 'gz-sim-magnetometer-system' "$source"; then
  awk '{ print }
    !done && /<world[ >]/ {
      print "    <plugin name=\"gz::sim::systems::Magnetometer\" filename=\"gz-sim-magnetometer-system\"/>"
      done = 1
    }' "$source" >"$cache/$world.sdf"
  echo "gazebo: world $world, with the Magnetometer system added (R4)"
else
  cp "$source" "$cache/$world.sdf"
  echo "gazebo: world $world"
fi

if ! docker image inspect "$image" >/dev/null 2>&1; then
  echo "gazebo: pulling $image (once)"
  docker pull "$image" >/dev/null
fi
versions=$(docker run --rm --entrypoint gz "$image" sim --versions | tr '\n' ' ')
echo "gazebo: gz-sim ${versions% } from $image, GPU: $gpu"

docker run -d --name gazebo --hostname gazebo "${network[@]}" "${gpu_flags[@]}" \
  -e "GZ_IP=$ip" "${env[@]}" "${mounts[@]}" \
  --entrypoint gz "$image" sim -v 3 -r -s --headless-rendering "/sagely/worlds/$world.sdf" >/dev/null
echo "gazebo: started at $ip (GZ_PARTITION=$partition); loading the world"

for _ in $(seq 90); do
  if [ "$(docker container inspect -f '{{.State.Running}}' gazebo)" != true ]; then
    echo "error: gazebo stopped; see: docker logs gazebo" >&2
    exit 1
  fi
  if docker exec gazebo gz topic -l 2>/dev/null | grep -q '^/world/.*/clock$'; then
    echo "gazebo: ready; start the drones now. Logs: docker logs -f gazebo"
    if [ "$gui" = 1 ]; then
      start_window
    fi
    exit 0
  fi
  sleep 2
done
echo "error: no world clock after 180 s; see: docker logs gazebo" >&2
exit 1
