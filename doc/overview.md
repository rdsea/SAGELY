# SAGELY testbed: infrastructure, services and policies


```
+-- gpu1 -----------------------------+
| gazebo          10.42.255.1         |
+-----------------+-------------------+
                  | sim_net (overlay): Gazebo <-> PX4
+-----------------v-------------------+
| ws1: one Compose project per drone  |
|  drone_n    PX4, etcd, client       |
|  envoy_n    10.43.0.n:8000          |
|  opa_n      decides for envoy_n     |
|  backend_n  an echo, until W7       |
|  spire_agent_n         (--spire)    |
+-----------------+-------------------+
                  | swarm_net (overlay): the "radio"
+-----------------v-------------------+
| ground1: the ground project         |
|  ground     10.43.255.1             |
|  uplink     the drone door :1342,   |
|             the clusters :8080/9080 |
|  gcs_opa    door.rego, onboard.rego |
|  gcs        registry, control       |
|  gcs_router MAVLink, QGroundControl |
|  spire_server          (--spire)    |
+-----------------+-------------------+
                  | plain TCP to the cluster's gateway
+-----------------v-------------------+
| cloud: k3s on cPouta                |
|  object classification app          |
+-------------------------------------+
```

| Tier | Machine today | Runs | Declared in |
|---|---|---|---|
| simulator | gpu1 | Gazebo, in the container `gazebo` | the site file: role `gazebo` |
| drones | ws1, at most 8 drones | one Compose project per drone | the infra file: groups; the site file: roles `airframes` and `companions` |
| ground (GCS) | ground1 | the ground project | the site file: role `ground` |
| clusters | the cloud: k3s on cPouta. The edge (k3s on ground1) is written, not built yet | the object classification app; later Istio, OPA and the SAGELY platform | the infra file: `clusters`; `infrastructure/input.yml` |

## 3. Declaring the infrastructure

### 3.1 Three files

| File | Says | Addresses | Changes when |
|---|---|---|---|
| `experiments/infra/<name>.yml` (`kind: Infra`) | the drones in groups, the clusters, the Gazebo world, the network effects on each hop | none | the experiment changes |
| `experiments/sites/<name>.yml` (`kind: Site`) | the machines: how to reach their Docker, their CPU type, their roles, how many drones each runs; the networks | none; they go in `<name>.local.yml`, which git ignores | the lab changes |
| `infrastructure/input.yml` | each cluster: what built it, and its kubeconfig or its address | none; they go in `input.local.yml`. Kubeconfigs stay in `infrastructure/`, where git ignores them | a cluster is built or moves |

Why three files: the infra file is the same on every lab. The site file is
one lab. The clusters file serves all experiments.

### 3.2 The infra file

```yaml
# An example infra file. It passes ./swarmctl check and plan.
apiVersion: sagely/v1alpha1
kind: Infra
metadata:
  name: my-infra
  description: Four drones, three spares, the GCS, and a cloud cluster.

world: drones_world              # the Gazebo world

drones:                          # groups; their order gives the numbers, from 101
  survey:
    size: 4                      # drones that start with the run
    spares: 3                    # drones that join later, once accepted
    model: x500_sagely_cam       # the Gazebo model of the airframe
    spawn: {origin: [268.08, -128.22, 3.86], yaw: -0.7, step: [2.0, 2.0]}
    companion: with_airframe     # the drone's containers run next to its PX4

clusters:                        # built by infrastructure/ (section 3.4)
  cloud: {workers: 2}            # k3s: a server and 2 agents

registry: ground                 # the drones' registry is the gcs (D16)

links:                           # netem per hop: declared, not applied yet
  radio: {delay: 20ms, jitter: 5ms, loss: 1%, rate: 20mbit}
```

| Key | Says | Today |
|---|---|---|
| `drones.<group>` | a group of drones. The order of the groups gives the drone numbers, from 101 | used |
| `size` | the drones that start with the run | used |
| `spares` | the drones that join later, once the GCS accepts them | used (steps J1 to J4) |
| `model` | the Gazebo model | used; `x500_sagely_cam` flies as `x500` until it is built |
| `spawn` | where the group's first drone starts, and the step to the next one | used |
| `camera` | the camera's size and rate | kept in the placement, not used yet |
| `companion` | where a drone's containers run: `with_airframe`, or on hosts with `labels` | `with_airframe` only. `generate` stops for `labels` (D8, D14) |
| `clusters.<name>.workers` | the nodes besides the k3s server | checked. `infrastructure/` builds the clusters |
| `world` | the Gazebo world | used in the build's `gazebo.sh` command |
| `registry` | where the drones register: `ground` (the gcs, D16), or `edge` (the older `service_discovery`) | used. Spares and SPIRE need `ground` |
| `links` | network effects per hop (netem): `radio`, `uav_uav`, `backhaul` | checked, not applied yet |

### 3.3 The site file

```yaml
# An example site file. It passes ./swarmctl check and plan.
apiVersion: sagely/v1alpha1
kind: Site
metadata: {name: my-lab}

hosts:
  gpu1:
    docker: ssh://gpu1               # how swarmctl reaches the host's Docker
    arch: arm64
    roles: [gazebo]                  # the simulator (one host)
  ground1:
    docker: ssh://ground1
    arch: amd64
    roles: [ground]                  # the GCS services (one host)
  ws1:
    docker: unix:///var/run/docker.sock
    arch: amd64
    roles: [airframes, companions]   # the drones: PX4, and the drone's services
    max_drones: 8

network:
  manager: ws1                       # starts the Docker swarm; the others join
  sim_net:   {driver: overlay, subnet: 10.42.0.0/16}   # Gazebo <-> PX4
  swarm_net: {driver: overlay, subnet: 10.43.0.0/16}   # drones <-> GCS: the "radio"

ground: {host: ground1}
```

Its local file, `my-lab.local.yml`, holds only the private values, and git
ignores it:

```yaml
# my-lab.local.yml: only hosts.<host>.docker and hosts.<host>.nic
hosts:
  gpu1: {docker: ssh://me@192.168.1.10}
  ground1: {docker: ssh://me@192.168.1.11}
```

| Key | Says |
|---|---|
| `hosts.<name>.docker` | how `swarmctl` and the scripts reach the host's Docker: `unix://`, `ssh://` or `tcp://` |
| `arch` | `amd64` or `arm64`. The drone image is amd64 only |
| `roles` | `gazebo` (one host), `ground` (one host), `airframes` (the drones' PX4), `companions` (the drones' services). Today a drone host has both of the last two |
| `max_drones` | the most drones on this host. `plan` fills the drone hosts in file order |
| `labels`, `profile` | for placing companions and service variants; not used yet |
| `nic` | the wired card for a `macvlan` `swarm_net` (D20) |
| `network.manager` | the host that starts the Docker swarm, for overlays (D13) |
| `network.sim_net`, `network.swarm_net` | each network's driver and subnet. `sim_net` joins Gazebo and PX4. `swarm_net` is the "radio" between the drones and the ground |
| `network.pod_nets`, `network.link_nets` | each drone's own networks: `10.44.N.0/24` and `10.45.N.0/24` |
| `network.lan_mbit` | the LAN's speed; not used yet |
| `ground.host` | the host with the role `ground` (D19) |

The sites in the repo:

| Site | Machines | Networks |
|---|---|---|
| `local` (built in, the default) | this machine, at most 4 drones | bridges |
| `lab-3pc` (the lab today) | gpu1: Gazebo; ws1: the drones; ground1: the GCS | overlays; ws1 is the manager |
| `lab-gcs` | gpu1: Gazebo; ground1: the drones and the GCS | `sim_net` overlay, `swarm_net` bridge |
| `lab` | the earlier plan: Gazebo and the drones on ws1, companions on Jetsons | `swarm_net` macvlan (D20) |

### 3.4 The clusters

```yaml
# infrastructure/input.yml (shortened)
clusters:
  cloud:
    provider: cpouta # built by cPouta-to-k3s
    kubeconfig: k3s.yaml
  edge:
    provider: lan # built by infrastructure/edge (Ansible)
    kubeconfig: edge/k3s.yaml
```

| Key | Says |
|---|---|
| `provider` | what built it: `cpouta`, `lan` (`infrastructure/edge/`), `kind`, or `docker` (containers on one machine, no Kubernetes) |
| `kubeconfig` | its file, from `infrastructure/`. The gateway is its server address, port 80 |
| `address`, `port` | the gateway, when there is no kubeconfig, or another one. The address goes into `input.local.yml` |
| `network` | a Docker network that the ground joins to reach the gateway, e.g. `minikube` |

`plan` checks that each cluster of the infra file is here. `generate` points
the ground's uplink at each cluster's gateway. Addresses never go into
`placement.yml`, and `generate` never prints a kubeconfig.

| Part | Built by | State on 2026-12-07 |
|---|---|---|
| the cloud | the sibling repo cPouta-to-k3s: k3s v1.33.0+k3s1, Cilium 1.18.0. Its kubeconfig goes to `infrastructure/k3s.yaml` | runs. Traefik is its gateway on port 80 |
| the edge | `infrastructure/edge/` (Ansible): Docker and k3s on ground1, with its own address ranges | written, not run |
| Istio and the SAGELY platform on a cluster | `ansible-playbook infrastructure/platform.yml -e cluster=<name>`: Istio 1.32.0, OPA as Istio's authorizer, a new certificate for OPA's admission webhook, Jaeger, Prometheus, the platform's services | written; its tools and certificates are tested; not applied to a cluster. On the cloud, Traefik must go first |

### 3.5 Rules for the input files

- `./swarmctl check FILES` checks each file alone. Errors read
  `error: file:line: path: message`. Unknown keys are errors.
- A file's `metadata.name` equals its file name. A file in `infra/`,
  `deployments/` or `sites/` has that folder's `kind`.
- Names use lowercase letters, digits and `-`.
- Units are written as `tc` does: `20ms`, `1%`, `20mbit`.
- YAML 1.1 reads `no`, `yes` and `off` as booleans, and `1:30` as 90. Quote
  such values.
- `./swarmctl schema` writes JSON Schemas (`experiments/schema/`), so that
  an editor checks the files as you type.
- Addresses, users and kubeconfigs stay in the gitignored local files.

## 4. Deploying services on the infrastructure

### 4.1 The deployment file

The lab runs this one today:

```yaml
# experiments/deployments/cloud-only.yml (setting 1)
# yaml-language-server: $schema=../schema/deployment.schema.json
apiVersion: sagely/v1alpha1
kind: ServiceDeployment
metadata: {name: cloud-only}
drones:
  survey: {services: [client], send_to: cloud}
clusters:
  cloud: {apps: {object_classification: {replicas: 1}, collector: {replicas: 1}}}
params:
  client: {upload_hz: 1}
policy: {initial: policies/base.rego}
```

All the keys, with what each one does:

```yaml
# An example deployment file. It passes ./swarmctl check and plan.
apiVersion: sagely/v1alpha1
kind: ServiceDeployment
metadata: {name: my-deployment}

drones:                          # per group of the infra
  survey:
    services: [client]           # what each drone runs
    send_to: cloud               # where the group's uploads go
    callers: [same]              # groups that may call this group (D17)

clusters:                        # per cluster of the infra
  cloud:
    apps: {object_classification: {replicas: 1}}

params:                          # values per service
  client: {upload_hz: 1}         # images per second
  gcs: {active_timeout: 180}     # seconds from accept to active (J4)

policy:
  initial: policies/base.rego    # the drones' first policy, in experiments/
```

| Key | Says | Today |
|---|---|---|
| `drones.<group>.services` | what each drone of the group runs | `client` only. For other names (`detector`, `forwarder`), `generate` warns and builds the drones without them (D18) |
| `send_to` | the cluster that gets the group's uploads | used: the client asks the gcs (`GET /services`) for that cluster's URL through the uplink |
| `callers` | the groups that may call this group's services; `same` is the group itself (D17) | checked, and kept in the placement; not turned into policy yet |
| `clusters.<name>.apps` | the cluster's apps and their replicas | listed by `plan`. The apps are deployed outside `swarmctl` (section 4.8) |
| `apps.<app>.send_to` | another cluster for the app's results | checked |
| `params.client.upload_hz` | the client's images per second | used |
| `params.gcs.active_timeout` | the seconds from accept to `active`, 10 to 3600, default 180 | used, with `--spire` |
| other `params` | values for other services | kept; checked once services have manifests (D18) |
| `policy.initial` | the drones' first Rego policy, a file in `experiments/` | used: each drone's `policy.rego`. Without it: `swarm_simulation/policy/policy.rego` |
| `policy.size_kb` | a policy size, for the ICWS experiments | not used yet |

### 4.2 From the files to the containers

```
infra file + deployment file + site file + infrastructure/input.yml
     |   ./swarmctl check    each file alone
     |   ./swarmctl plan     all of them together
     v
build/<site>/placement.yml   numbers, machines, addresses, ports; no secrets
     |   ./swarmctl generate [--spire] [--images DIR]
     v
build/<site>/                every file that runs it; needs no repo
     |   copy it to each machine; run its README.md's steps
     v
containers on gpu1, ws1 and ground1
```

`plan` on the example files above prints:

```
my-infra + my-deployment on my-lab
  drones      drone_101-104: group survey; client; send_to cloud
  spares      drone_105-107: group survey; join once the gcs admits them
  airframes   ws1 (7 of max 8)
  companions  ws1 (7 of max 8)
  gazebo      gpu1 at 10.42.255.1, world drones_world
  ground      ground1 at 10.43.255.1
  clusters    cloud (cpouta): object_classification
warning: service client has no manifest yet (D18): not checked
```

What `plan` decides:
- **Numbers:** from 101, group by group; the spares come after the drones.
  A drone's number is also its MAVLink system ID.
- **Machines:** each drone goes on a drone host, in file order, up to its
  `max_drones`.
- **Addresses:** drone n has `10.42.0.n` on `sim_net`; on `swarm_net`,
  `10.43.0.n` for its Envoy and `10.43.1.n` for the drone; `10.44.n.0/24`
  for its pod network. Gazebo has `10.42.255.1`, the ground `10.43.255.1`.
- **Ports:** drone n's MAVLink goes to the ground's `gcs_router` on port
  15000 + n. The ground has the drone door on 1342, and the clusters on 8080
  (edge) and 9080 (cloud).

### 4.3 What the build holds

`generate` writes, into the folder of `placement.yml`:

| Path | What it is |
|---|---|
| `README.md` | the steps, machine by machine, and the checks |
| `networks.sh` | the Docker swarm and the networks, on each machine |
| `gazebo.sh` | Gazebo in a container |
| `ground/` | the ground project: `compose.yml`, `uplink.yaml` (Envoy), `gcs_router.conf`, the gcs's source (`gcs/`), its policies (`opa/`), its first data (`drones.json`, `onboard/`), and with `--spire` `spire/server.conf` |
| `drones/drone_<n>/` | one Compose project per drone: `compose.yml`, `envoy.yaml`, `policy.rego`, `client_config.yaml`, `px4-rc.mavlink`, `tmuxinator.yml`, and with `--spire` `spire-agent.conf` |
| `shared/` | what the drones mount: the client's code, three scripts, the images that the clients upload |
| `policy_push.yaml`, `policy_push.sh` | the drones' policy push (section 5.2) |
| `spire_tokens.sh` | with `--spire`: the drones' join tokens |

### 4.4 The services on a drone

Each drone is one Compose project with the drone's name, e.g. `drone_101`,
in the build's `drones/drone_<n>/`. Drone n has three networks:

| Network | Kind | Who is on it | For |
|---|---|---|---|
| `sim_net` | overlay, for all drones | `drone_n` at `10.42.0.n`; Gazebo at `10.42.255.1` | Gazebo and PX4; the old policy push (section 5.2) |
| `swarm_net` | overlay, for all drones: the "radio" | `drone_n` at `10.43.1.n`; `envoy_n` at `10.43.0.n`; the ground at `10.43.255.1` | everything between the drones and the GCS (section 4.6); etcd between the drones |
| `drone_n_pod` | a bridge, for this drone only | `10.44.n.0/24`: `drone_n` at `.2`, `envoy_n` at `.4`, `opa_n` at `.5`, `backend_n` at `.11`. The companion (W7) is planned at `.3` | the drone's own parts |

Its containers:

| Container | Image | Does |
|---|---|---|
| `drone_n` | `hongtringuyen/client_drone_ros2_px4:secassured_poc` | the airframe and the drone's software, in tmux windows (below) |
| `envoy_n` | `envoyproxy/envoy:v1.40.2` | **The drone's door**, port 8000 on `10.43.0.n`. It asks `opa_n` about each call in (gRPC, port 9191), then passes the call to `backend_n`. **With `--spire`, also the client's way to the GCS:** the client calls `10.44.n.4:1342` in plain HTTP, and Envoy sends the call on to `10.43.255.1:1342` inside mTLS, with the drone's certificate. On that way, it trusts only the uplink's certificate (`spiffe://sagely/ground/uplink`) |
| `opa_n` | `openpolicyagent/opa:latest-envoy` | decides for `envoy_n` with `policy.rego` (rule `envoy/authz/allow`). Its API, port 8181 on the pod network, takes the policy push |
| `backend_n` | `hashicorp/http-echo:0.2.3` | answers each call with "hello from backend". It stands in for the companion (W7) |
| `spire_agent_n` | `ghcr.io/spiffe/spire-agent:1.16.0` | with `--spire`, on the drones that run the client. It shares `envoy_n`'s network and processes. It proves the drone to the SPIRE server once, with the join token. Then it gives `envoy_n` its certificate, `spiffe://sagely/uav/drone_n`, through a Unix socket. The certificate lives 1 hour, and the agent renews it |

The tmux windows of `drone_n` (`tmuxinator.yml`), in order:

| Window | Runs | Starts | Does |
|---|---|---|---|
| `Onboard` | `onboard.sh`, which runs `python3 -m client_drone.register` | first; only in a spare that asks to join (J4, `--spire`) | asks the GCS to join, and waits for the accept. Then it writes `/run/sagely/accepted.json`, which PX4 and etcd wait for |
| `Micro_XRCE_Agent` | `MicroXRCEAgent udp4 -p 8888` | at once | PX4's bridge to ROS 2 (uXRCE-DDS), inside the container |
| `PX4_Autopilot` | PX4 SITL | after 3 s; in a spare that asks, after the accept | the autopilot. Gazebo flies its model, over `sim_net`. `px4-rc.mavlink` sends its MAVLink to the GCS |
| `Drone_Cluster` | `entrypoint_etcd.sh` | after 6 s, on the drones that run the client; in a spare that asks, after the accept | starts the drone's etcd member. Once etcd is healthy, it starts the client and the policy receiver (`trigger_request.sh`), and starts them again when they stop |

What runs in the `Drone_Cluster` window:

| Process | Does | Code |
|---|---|---|
| etcd | one member per drone that runs the client. The members talk on `swarm_net` (`10.43.1.n:2380`). Its client port, `127.0.0.1:2379`, serves only this drone. A spare joins as a learner, through the GCS (J2) | `scripts/entrypoint_etcd.sh` |
| the client | a ROS 2 node. **Every drone:** its group's election in etcd (every 0.5 s), a heartbeat to the GCS (every 2 s), and its commands (every 3 s). **The group's leader also** tells the GCS that it leads, adds to the group's counter (every 5 s), asks the GCS where to send (`GET /services`), and uploads `upload_hz` images per second. **A member of etcd also** runs the GCS's etcd commands (J2) | `client_drone/client.py`, `member.py`, `election.py`, `etcd_admin.py` |
| the policy receiver | takes a policy from PX4 (MAVLink FTP, UDP 14561), puts it into `opa_n`, and reports to the sender | `client_drone/receive_ftp.py` |

- Each drone's ROS 2 nodes see only their own container
  (`ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST`, D10).
- The client's code, three scripts and the images come from the build's
  `shared/` folder. So a code change needs `generate` and a restart, not a
  new image ([client_drone README](../swarm_simulation/src/client_drone/README.md)).
- A drone of a group without `client` runs only the XRCE agent and PX4,
  next to its Envoy, OPA and echo backend.

### 4.5 The services on the GCS

The ground project is in the build's `ground/`. All its containers share the
network of the container `ground`. So they share one `127.0.0.1`, and two
addresses:
- `10.43.255.1` on `swarm_net`: the drones' side.
- `10.46.0.2` on `ground_net`: your side. `ground_net` is a bridge on
  ground1, and its gateway, `10.46.0.1`, is ground1 itself. The way out to
  the clusters goes through it too.

| Container | Image | Listens on | Does |
|---|---|---|---|
| `ground` | `registry.k8s.io/pause:3.10.1` | | holds the two addresses. It publishes the operator door on ground1's `127.0.0.1:8000` |
| `uplink` | `envoyproxy/envoy:v1.40.2` | `10.43.255.1`: 1342 (the drone door); 8080 (the edge) and 9080 (the cloud), for each cluster with a gateway | **The drone door:** with `--spire`, it takes only calls with a drone's certificate (mTLS). For each call, it asks `gcs_opa`, then passes the call to the gcs on `127.0.0.1:1343`. **The ways to the clusters:** for each new connection, it asks `gcs_opa`, then pipes the bytes to the cluster's gateway. It waits 0.5 s for `gcs_opa`; no answer means no |
| `gcs_opa` | `openpolicyagent/opa:1.22.2-envoy-static` | `127.0.0.1`: 8181 (its API), 9191 (the uplink's questions) | decides with `door.rego`, and with `--spire` also with `onboard.rego` (section 5). It listens on the loopback only: on the radio address, a drone could change its policy |
| `gcs` | `sagely/gcs:0.7.0`, built from `ground/gcs/` | `10.46.0.2:8000` (the operator door); `127.0.0.1:1343` (the drone door, behind the uplink) | the GCS's own service (below) |
| `gcs_router` | `sagely/mavlink-router:v4`, built from `ground/mavlink-router/` | `10.43.255.1`: one UDP port per drone, 15000 + n; `127.0.0.1:14551` for the gcs | MAVLink between each drone's PX4, the gcs and QGroundControl. QGroundControl's copy goes to `10.46.0.1:14550`, that is to ground1 |
| `spire_server` | `ghcr.io/spiffe/spire-server:1.16.0` | `10.43.255.1:8081` | with `--spire`: the drones' agents prove themselves here with their join tokens, and renew their certificates. The gcs drives it through its admin socket |

The gcs is one Python process (FastAPI). It keeps its state in SQLite
(`/var/lib/gcs/gcs.db`): a restart keeps it, and a new container starts
empty. Its parts:

| Part | Does | Runs |
|---|---|---|
| the MAVLink link | reads each drone's HEARTBEAT, position, battery and STATUSTEXT. It sends the commands (`COMMAND_LONG`), and waits for each `COMMAND_ACK` | sends its own HEARTBEAT every 1 s, as sysid 250 |
| the registry | the groups' leaders and counters, each drone's commands, lost drones and leaders, and the events | checks every 1 s: a drone is lost after 6 s without MAVLink and without a call; a leader after 15 s without a call |
| discovery | answers `GET /services`: each cluster's URL through the uplink, and whether it answers | asks each cluster's gateway, through the uplink, every 10 s |
| control | the operator door: commands, groups, moves, task parameters (section 4.9) | when you call |
| onboarding | spares: their slots and the admit (J1); requests to join, with accept and refuse (J4), decided with `onboard.rego` | checks each accepted drone every 1 s, until it is `active`, or until `active_timeout` (180 s) passes |
| etcd joins (J2) | gives an etcd command (add, promote, remove) to a member's client, and reads the result | when a spare asks |
| OPA's data (J1) | writes `data.drones` into `gcs_opa` | when a drone joins or leaves, and every 10 s |
| identity (J3) | the drones' join tokens and SPIRE entries, and their removal; the uplink's certificate | mints the uplink's certificate every 10 minutes |

The ground's ports, in one place:

| Port | On | Is |
|---|---|---|
| 1342 | `10.43.255.1` | the drone door (`uplink`) |
| 8080, 9080 | `10.43.255.1` | the ways to the edge and the cloud (`uplink`) |
| 8443, 9443 | `10.43.255.1` | kept by `plan` for the clusters over TLS; used only with an `https://` gateway |
| 8081 | `10.43.255.1` | the SPIRE server |
| 15000 + n | `10.43.255.1` | drone n's MAVLink (`gcs_router`) |
| 8000 | `10.46.0.2`, and ground1's `127.0.0.1` | the operator door (`gcs`) |
| 1343 | `127.0.0.1` | the gcs's drone door, behind the uplink |
| 8181, 9191 | `127.0.0.1` | `gcs_opa`: its API, and the uplink's questions |
| 14551 | `127.0.0.1` | the gcs's MAVLink, to `gcs_router` |
| 9901 | `127.0.0.1` | the uplink's admin |

### 4.6 How a drone talks to the GCS

Every link between a drone and the GCS goes over `swarm_net`, to the
ground's one address, `10.43.255.1`. The drone always starts it. The GCS
never calls a drone over HTTP: the client asks for its commands. Only
MAVLink goes both ways.

```
drone n (ws1)                                   the ground (ground1), 10.43.255.1
PX4, 10.43.1.n       --UDP: MAVLink--------->   :15000+n  gcs_router --> gcs, QGroundControl
client, 10.43.1.n    --HTTP: the registry--->   :1342     uplink --gcs_opa--> gcs
   with --spire: client --> envoy_n (10.43.0.n), which adds mTLS --> :1342
leader's client      --HTTP: uploads-------->   :9080     uplink --gcs_opa--> the cloud's gateway
spire_agent_n,       --TLS: SPIRE----------->   :8081     spire_server
   10.43.0.n
```

`--gcs_opa-->`: the uplink asks `gcs_opa` first.

| What | From | To | How | Checked by | How often |
|---|---|---|---|---|---|
| **Telemetry, and the GCS's commands back** | PX4, `10.43.1.n` | `gcs_router`, port 15000 + n | MAVLink over UDP | `gcs_router` only: on drone n's port, only sysid n comes in, and only the ground's messages go out (sysids 245, 250, 251 and 255; QGroundControl is 255). OPA does not see MAVLink | PX4's streams, up to 50 messages per second each; a command when you send one |
| **The registry:** heartbeat, commands, leader, counter, discovery | the client, from `10.43.1.n`. With `--spire`, through `envoy_n`, from `10.43.0.n` | the drone door, port 1342, then the gcs | HTTP, with `Authorization: Basic <drone>:<group>`. With `--spire`, inside mTLS | `gcs_opa` (`door.rego`), on each call: the header's drone must be the caller, and the path one of the registry's (section 5.1, point 2) | heartbeat every 2 s, commands every 3 s, the counter every 5 s |
| **Joining:** etcd (J2), and the request to join (J4) | a spare's `entrypoint_etcd.sh`, and its `Onboard` helper | the drone door | HTTP, as above | `door.rego`; for J4 also `onboard.rego` | until the GCS answers |
| **Uploads** | the client of the group's leader, from `10.43.1.n`. Not through `envoy_n`, even with `--spire` | the uplink, port 9080 (the cloud) or 8080 (the edge), then the cluster's gateway | HTTP inside a TCP pipe: the uplink does not read it | `gcs_opa` (`door.rego`), once per connection: the source must be an `active` drone of the fleet. Then the cluster (point 5; not on the cloud yet) | `upload_hz` images per second |
| **Identity** (`--spire`) | `spire_agent_n`, from `10.43.0.n` | `spire_server`, port 8081 | SPIRE's own protocol, over TLS | SPIRE: the join token once, then the agent's certificate | at the first start; then renewals |

The drone's own Envoy checks only the calls into the drone (point 1). The
client's calls out leave without a check at the drone: the drone's Envoy as
its only way out is D9, not built yet.

The other links:
- **Drone to drone:** only etcd, on `swarm_net` (`10.43.1.n:2380`), for the
  groups' elections and the spares' joins. Nothing checks it.
- **Gazebo and PX4:** on `sim_net`, with Gazebo's transport.
- **The policy push (ICWS):** not through the GCS. The sender runs in
  Gazebo's network, and talks to PX4 on `sim_net` (section 5.2). In W10,
  the gcs takes this job.
- **Calls into a drone,** on its door `10.43.0.n:8000`: none in a normal run
  yet. The companion (W7) and calls between groups (D17) will use it.

**What the GCS knows of a drone.** From MAVLink: `connected`, `armed`,
`mode`, `position` and `battery`. From the client's calls:
`client_last_seen` and `leader`. `GET /drones` shows both. A drone is
`lost` when both stop for 6 s.

**A drone's first minute** (`drone_101`, with `--spire`):
1. `spire_tokens.sh` put its join token into `drones/drone_101/spire/`. At
   the start, `spire_agent_101` proves the drone to `spire_server` with it,
   and `envoy_101` gets its certificate.
2. After 3 s, PX4 starts, and adds its model to Gazebo's world. PX4 sends
   MAVLink to `gcs_router` on port 15101. The gcs sees its HEARTBEAT: the
   drone is `connected`.
3. After 6 s, etcd starts, and forms the cluster with the other drones that
   run the client.
4. Once etcd is healthy, the client starts. It sends its heartbeats and asks
   for its commands, through `envoy_101`. It takes part in its group's
   election.
5. The group's leader tells the GCS (`POST /notify-leader`), asks
   `GET /services` for the cloud's URL, and uploads to
   `http://10.43.255.1:9080/preprocessing`.

**A spare that asks to join** (`drone_105`, J4) starts with its `Onboard`
window:
1. Its agent gets its certificate, as above.
2. Its helper calls `POST /register` through `envoy_105`. The gcs reads the
   certificate's name, the caller's address (`10.43.0.105`), and the MAC
   that the ground sees for that address. It asks `onboard.rego`, which
   answers: refuse, ask you, or accept.
3. You accept it: `POST /onboarding/drone_105/accept`. The helper sees this
   at its next `GET /register` (every 3 s), and writes its file. PX4 and
   etcd start.
4. Its etcd joins as a learner (J2): it asks the door (`POST /etcd/join`),
   the gcs has a member add it, and a member promotes it once it has caught
   up.
5. The gcs checks it every second. It becomes `active` once PX4 is ready,
   its etcd member votes, and its client calls the door. Only then can its
   uploads pass the uplink, and only then does it take commands.

### 4.7 Start it: the lab today

The full steps, with their checks, are in the run guide (sections 6 to 9).
In short:

1. On ws1, plan and generate:

       ./swarmctl plan ground-cloud -d cloud-only -s lab-3pc --out build/lab-3pc
       ./swarmctl generate build/lab-3pc/placement.yml --images ~/sagely-images --spire

2. On ws1, in `build/lab-3pc`: `./networks.sh ws1 <its wired card>`. Copy
   the build to gpu1 and ground1. On each, join the swarm with the line
   that ws1 printed, then run `./networks.sh gpu1` or `./networks.sh ground1`.
3. On gpu1: `./gazebo.sh --world drones_world --ip 10.42.255.1`.
4. On ground1: `docker compose -f ground/compose.yml up -d --build`.
5. On ws1: `./spire_tokens.sh <you>@ground1` gets the drones' join tokens.
   Then start the drones together, because their etcd cluster needs it:
   `docker compose -f drones/drone_<n>/compose.yml up -d` for each.
6. A spare: on ws1, `./spire_tokens.sh <you>@ground1 drone_105`, then start
   it. On ground1, `curl -s localhost:8000/onboarding` shows its request.
   `curl -s -X POST localhost:8000/onboarding/drone_105/accept` accepts it.
   It becomes `active` once its PX4, etcd member and client work.

### 4.8 The clusters' apps

On the cloud runs the object classification app: `preprocessing`,
`ensemble` and two inference models, behind Traefik on port 80. The drones
reach it at `http://10.43.255.1:9080/preprocessing`, through the uplink.

`generate` does not deploy the clusters' apps. It only points the ground's
uplink at each cluster's gateway.

- The cloud: in the app's repo, `kubectl apply -k
  deployment/k8s/overlays/sagely-cloud-k3s` (run guide, section 5).
- The edge: `ansible-playbook infrastructure/platform.yml -e cluster=edge -e
  apps=applications/object_classification/deployment/edge` (written, not run).

### 4.9 Change it while it runs

The deployment file gives the first state. After the start, the gcs owns the
groups and the fleet, and keeps them in its database. It reads the build's
first groups (`ground/onboard/groups.json`) only for the groups that it does
not know yet, and the first onboarding lists (`ground/onboard/onboard.json`)
only when it has none. So your changes stay after a restart. You change the
state on its operator door, on ground1 (`127.0.0.1:8000`; from your PC
through `ssh -L`):

| Change | Call |
|---|---|
| a group's settings: `max_drones`, `models`, `accept` | `PUT /groups/<group>/settings` |
| a spare without SPIRE joins | `POST /slots/<name>/admit` |
| a spare that asks: accept or refuse it | `POST /onboarding/<name>/accept`, `.../refuse` |
| the onboarding lists: addresses, MACs, the name pattern | `PUT /onboarding/settings` |
| a drone moves to another group | `POST /drones/<name>/group` |
| a spare leaves | `DELETE /drones/<name>` |
| commands: `arm`, `takeoff`, `land`, `rtl`, `hold` | `POST /drones/<name>/commands`, `POST /groups/<group>/commands` |

`GET /docs` lists every call. QGroundControl works on ground1, or on your
own PC through ssh (run guide, section 9.1).

### 4.10 Declared, but not built yet

| What | Where it is declared | What is missing |
|---|---|---|
| services other than `client` (`detector`, `forwarder`) | `drones.<group>.services` | their images and manifests (D18); for a service in its own container, a way out through the drone's Envoy (D9) |
| calls between groups | `callers` (D17) | turning it into the drones' policy (W8) |
| the hops' network effects | `links` | `tc netem` on the hops |
| companions on other hosts (the Jetsons) | `companion: {labels: ...}` | the split of the drone container (D8) |
| the camera's size and rate | `camera` | its use in the drone's model |
| a policy size | `policy.size_kb` | its use in the push |
| missions: a flight plus tasks | services design, section 5 | the companion (W7), manifests with functions (W8), control (W9) |
| experiments over time: timelines, sweeps, metrics | scenario template, sections 3.2 to 3.6 | the scenario files and their runner |

## 5. Defining and deploying policies

### 5.1 Where OPA decides

| Point | It decides | Policy | Its data | Changed at runtime by | State |
|---|---|---|---|---|---|
| **1. The drone's door:** `envoy_n` on `10.43.0.n:8000`, asking `opa_n` | which calls reach the drone's services | the deployment's `policy.initial`, copied to `drones/drone_<n>/policy.rego`. Package `envoy.authz`, rule `allow` | none | the policy push (section 5.2) | runs. The first policy allows all (`experiments/policies/base.rego`) |
| **2. The GCS's drone door:** the uplink on port 1342 (HTTP), asking `gcs_opa` | a drone calls the registry in its own name only: the name in its header must be its certificate's SPIFFE ID (with SPIRE), or its address's drone (without) | `ground/opa/door.rego`. Package `gcs.door`, rule `allow` | `data.drones`: each drone's name, group, address and stage | the gcs rewrites `data.drones` through OPA's API when a drone joins or leaves, and every 10 s | built (W5, J3). Ran on 2026-12-06 |
| **3. The way to the clusters:** the uplink on 8080 and 9080 (TCP), asking `gcs_opa` once per connection | only the drones of the fleet that are `active`, and the ground itself, reach the clusters | `door.rego`: its rules without HTTP | `data.drones` | the same | built (J1, J4). Loaded on 2026-12-06; the drones' uploads through it are not checked yet |
| **4. Onboarding:** the gcs asks `gcs_opa` | for a drone that asks to join: refuse, ask the operator, or accept. Then, after accept: `ready`, then `active` | `ground/opa/onboard.rego`. Package `gcs.onboard`, rules `decision` and `status` | none in OPA. The gcs puts its settings (lists, groups) into each question, so OPA keeps no state, and its decision log shows what it checked | the operator: `PUT /onboarding/settings`, `PUT /groups/<group>/settings`, `POST /onboarding/groups/<group>/accept` | built (J4, with `--spire`). Ran on 2026-12-06 |
| **5. The clusters' services:** Istio, asking an OPA sidecar in each pod | which requests reach the app's services (all but `/health`) | a Rego file in the ConfigMap `opa-policy`, e.g. `policy_change_management/policy/policy_cluster.rego`. Package `istio.authz`, rule `allow` | in the policy | `apply_policy_cluster.py` replaces the ConfigMap (section 5.2) | used in the ICWS 2025 experiments (kind). Part of `platform.yml`; not on the cloud yet |

The pieces of point 5, in `src/sagely/k8s_deployment/`:
- `monitoring/external_provider.yml`: Istio's mesh settings name OPA as the
  authorizer `opa-ext-authz-grpc` (port 9191).
- `istio-opa/opa_authz.yml`: an `AuthorizationPolicy` with `action: CUSTOM`
  sends each request, except `/health`, to that authorizer.
- `istio-opa/opa_controller.yml`: an admission webhook adds the OPA sidecar
  to each pod in a namespace labelled `opa-istio-injection: enabled`.
- `istio-opa/opa_config.yml`: OPA's settings (rule `istio/authz/allow`), and
  the ConfigMap `opa-policy` with the policy.

### 5.2 How a policy reaches OPA

**At build time.** `generate` copies each policy and its first data into the
build:

| Source in the repo | In the build | Loaded by |
|---|---|---|
| `experiments/policies/<name>.rego` (the deployment's `policy.initial`) | `drones/drone_<n>/policy.rego` | `opa_n`, at its start |
| `swarm_simulation/src/ground_control_station/policy/door.rego` | `ground/opa/door.rego` | `gcs_opa`, at its start |
| `.../policy/onboard.rego` (with `--spire`) | `ground/opa/onboard.rego` | `gcs_opa`, at its start |
| the placement | `ground/drones.json` (`data.drones`), `ground/onboard/*.json` (the gcs's first groups, spares and lists) | `gcs_opa` and the gcs, at their start |

To change a ground policy, edit its source, run `generate` again, and copy
the build. Then, on ground1, start OPA again with the new file:
`docker compose -f ground/compose.yml up -d --force-recreate opa`.

**At runtime.**

- **The ground's data:** the gcs writes `data.drones` through OPA's API
  (`PUT /v1/data/drones`). The settings travel in each question's input.
  `docker logs gcs_opa` shows each decision with its input.
- **The drones' policy: the push (ICWS 2025).** The sender
  (`send_FTP_px4.py`) sends a Rego file with MAVLink FTP to each drone's PX4
  (UDP 14560 on its `sim_net` address). The drone's receiver
  (`receive_ftp.py`) puts it into `opa_n` through OPA's API (`PUT
  /v1/policies/policy/policy.rego`), and reports back to the sender (UDP
  16000 + n). In the build: `./policy_push.sh POLICY.rego`, with the targets
  in `policy_push.yaml`. It runs in Gazebo's network. Today it uses the
  drone image, which is amd64 only, so it cannot run on gpu1 yet.
- **The clusters' policy:** `python src/apply_policy_cluster.py POLICY.rego`
  (in `src/sagely/policy_controlplane/policy_change_management/`) replaces
  the ConfigMap `opa-policy`. The kubelet then updates the file in the pods.
  For the ICWS experiments, kind's `syncFrequency` was set to `0.5s` to make
  this fast.

**Planned, not built yet** (services design, sections 4.4 and 7, D33): the
cloud keeps the policies. The GCS always opens the connections, and the
cloud never connects to the GCS:
- `gcs_opa` polls its bundle (policy and data) from the cloud's gateway.
- The gcs pulls the drones' bundle, and pushes it to the drones.
- The policy chain in the cloud makes the bundles: `context_management`
  reports an anomaly, the planner writes a policy, the coordinator picks the
  targets, and change management applies it (`src/sagely/`). Its parts
  exist; their connections are not finished.

### 5.3 Identity: what a policy can trust

- **Without SPIRE.** The client names itself in a header
  (`Authorization: Basic <drone>:<group>`). The door checks that the name is
  the drone of the caller's `swarm_net` address. Nothing proves the name.
- **With SPIRE** (`generate --spire`, J3). A SPIRE server runs on ground1
  (SPIRE 1.16.0, trust domain `sagely`). Each drone that runs the client has
  an agent. The gcs makes a join token for each one (`./spire_tokens.sh`;
  a token works once, within 1 hour). Then:
  - the drone's Envoy gets the certificate `spiffe://sagely/uav/<drone>`
    from its agent, and calls the GCS door with mTLS;
  - the uplink has `spiffe://sagely/ground/uplink`, and takes only such
    calls;
  - `door.rego` compares the header's name with the certificate's;
    `onboard.rego` checks the certificate, the address, the MAC and the
    request.
- **The MAC is a weak check on Docker's networks.** On an overlay, the MAC
  follows from the address (`02:42` and the address). The first lab run
  showed it (2026-12-06; onboarding design, 4.5). So the certificate is the
  strong check.

### 5.4 Write and test a policy

| Point | Edit | Package, rule | The input holds | Tests |
|---|---|---|---|---|
| the drone's door | a file in `experiments/policies/`, named in `policy.initial` | `envoy.authz`, `allow` | Envoy's check request: `input.attributes.request.http` (method, path, headers), the source address | none in the repo. Examples: `src/sagely/policy_controlplane/policy_change_management/policy/`, `experiments/ICWS2025/policy_drone_test/` |
| the GCS door and the way to the clusters | `swarm_simulation/src/ground_control_station/policy/door.rego` | `gcs.door`, `allow` | Envoy's check request, with `source.principal` (the SPIFFE ID); `data.drones` | `door_test.rego` |
| onboarding | `.../policy/onboard.rego` | `gcs.onboard`, `decision` and `status` | `principal`, `source`, `mac`, `request` (name, sysid, group, model), `state`, `settings` | `onboard_test.rego` |
| the clusters' services | a Rego file for the ConfigMap | `istio.authz`, `allow` | Istio's check request | none in the repo |

Test the ground's policies with OPA:

    opa test swarm_simulation/src/ground_control_station/policy
    opa check --strict swarm_simulation/src/ground_control_station/policy

Three rules from the ground's policies:
- **Deny by default.** `door.rego` starts with `default allow := false`.
- **Write each condition positively.** In Rego, a check on a missing value
  is undefined, even under `not`. So `onboard.rego` accepts only when a rule
  `passes` holds, and reads each value with a default that refuses.
- **Put the settings into the input.** Then OPA keeps no state, and its
  decision log shows what it checked.

