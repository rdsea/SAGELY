# Scenario template for experiments

Date: 2026-11-29 · Status: proposal · Commit checked: `7961339`
Builds on: [design sketch](20261110-design-sketch.md) (D7–D18) · `cPouta-to-k3s` at `f395680`

You want to describe a test once: how many drones, in which groups, how the
groups work together, where they send data (an edge cluster or a cloud
cluster), what the network does, and what happens over time. Then you want to
run the same test on one machine, on several machines, or with a cloud
cluster on cPouta. This note proposes how. Nothing here was run.

## 1. Summary

1. **Three files.** A *scenario* says what to test. A *site* says where:
   hosts and clusters. `versions.env` says with which versions (D15). The same
   scenario runs on another site without change.
2. **Validate, then expand.** Load the YAML into pydantic models, as
   `generate_configs.py` already does, and reject unknown keys. A `sweep`
   section turns one scenario into many runs.
3. **Run in phases, like cPouta-to-k3s:** `plan`, `up`, `run`, `down`. The
   drone configs are rendered after `up`, from real outputs such as
   `terraform output -json` and the gateway addresses.
4. **Reuse cPouta-to-k3s for the cloud cluster.** Call it as a tool; do not
   copy it. Fix a few small things in it first (appendix).
5. **Wait on health, not on time.** Replace `sleep 180` with checks:
   heartbeats, ready pods, bundle revisions.
6. **Every run writes a lock file** (`resolved.yml`) with everything needed
   to repeat it.

The first step (schema, sweep expansion, placement, address allocation,
checks) is plain Python and needs no Docker. It can start now.

## 2. What to take from cPouta-to-k3s

| cPouta-to-k3s | For SAGELY |
|---|---|
| One declarative `input.yml` | yes: scenario and site files |
| `input.local.yml`, gitignored, read on top of `input.yml` | yes: `<site>.local.yml` for user names, addresses, key paths |
| Go templates rendered from one model | yes, in Python: jinja2, as the generator does today |
| Two phases: the inventory is rendered after `terraform output -json` | yes: drone configs are rendered after `up` (section 4) |
| Infrastructure only: network, VMs, k3s | extend: groups, links, timeline, metrics, sweep |
| No validation; some input keys are silently ignored (appendix) | change: pydantic with `extra="forbid"` |
| Steps run by hand, in README order | change: one CLI that runs and logs the steps |

Keep SAGELY in Python and cPouta-to-k3s in Go. The runner calls it.

## 3. The files

```
versions.env                       one lock for all versions (D15)
experiments/
  scenarios/<name>.yml             what to test             (committed)
  sites/<site>.yml                 where to run it          (committed, no secrets)
  sites/<site>.local.yml           private values           (gitignored)
  schema/*.schema.json             exported from pydantic, for editor completion
  results/<scenario>/<run_id>/     output                   (gitignored)
swarm_simulation/scenario/         schema.py, plan.py, render.py, run.py, providers/
```

How today's parts map to it:

| Today | In the template |
|---|---|
| `generate_configs.py`: `InputConfig` (`gazebo`, `drone`, `network`) | replaced by `Scenario` and `Site`; the per-drone rendering stays |
| `input_config.yml`: `start_ip`, `end_ip`, `drone_model`, `px4_gz_model_pose` | `groups.<g>.size`, `model`, `spawn`; sysids are allocated |
| `scripts/add_latency.sh` | `links` and the `set_link` event |
| `experiments/ICWS2025/run_all_experiment.sh`, `run_experiment.py` | `sweep`, `timeline`, `measure` (section 6) |
| `infrastructure/kind-config.yaml`, `Tiltfile`, `deploy_istio.sh` | the edge cluster provider |
| cPouta-to-k3s | the cloud cluster provider |

### 3.1 Scenario

| Key | Meaning |
|---|---|
| `metadata` | name, description, seed |
| `site` | default site; `--site` on the command line overrides it |
| `world` | Gazebo world, and the lowest real-time factor that still counts |
| `groups` | map of groups (below) |
| `clusters` | per cluster of the site: which apps, how many replicas, cluster settings |
| `registry` | `place: ground` or `edge` (D16) |
| `links` | extra delay, jitter, loss and rate per link class |
| `workload` | camera size and rate, detector rate, upload rate |
| `policy` | initial policy and policy size |
| `params` | free values: passed to services as environment variables, and recorded |
| `timeline` | events, in order |
| `measure` | metrics, repeats, retries, what to collect |
| `sweep` | values to vary |

A **group** is the unit for four things: placement (where its companions
run), deployment (`swarmctl deploy --group`), access (who may call it) and
data target (`send_to`). Groups work together through drone-to-drone calls
(D17): `callers` lists the groups that may call a group's services.

Example. Survey drones detect objects and send them to the edge. Relay drones
read the survey drones' latest detections and send a summary to the cloud.

```yaml
# experiments/scenarios/survey-edge-cloud.yml
# yaml-language-server: $schema=../schema/scenario.schema.json
apiVersion: sagely/v1alpha1
kind: Scenario
metadata:
  name: survey-edge-cloud
  description: Survey drones detect and send to the edge; relay drones summarize to the cloud.
  seed: 42

site: lab                          # experiments/sites/lab.yml, plus lab.local.yml

world: {name: drones_world, rtf_min: 0.9}

groups:
  survey:
    size: 4
    model: x500_sagely_cam         # SAGELY model with a 640x480 camera (design sketch 5.3)
    spawn: {origin: [268.0, -128.0, 3.9], pattern: line, spacing: 4.0}
    companion: {labels: [jetson]}  # or: with_airframe
    services: [client, detector]
    send_to: edge
    callers: [same, relay]         # groups that may call this group's services (D17)
  relay:
    size: 2
    model: x500_sagely_cam
    spawn: {origin: [268.0, -140.0, 3.9], pattern: line, spacing: 4.0}
    companion: with_airframe
    services: [client, forwarder]
    send_to: cloud
    callers: [same]

clusters:                          # names from the site file
  edge:  {apps: {object_classification: {replicas: 1}}}
  cloud: {apps: {object_classification: {replicas: 3}}}

registry: {place: ground}          # ground | edge (D16)

links:                             # added on top of the real network, with netem
  uav_uav:    {delay: 5ms, jitter: 2ms, loss: 0%}
  uav_ground: {delay: 20ms, jitter: 5ms, loss: 1%}
  uav_edge:   {delay: 20ms, jitter: 5ms, loss: 1%, rate: 20mbit}
  uav_cloud:  {}                   # the real path to cPouta, nothing added

workload:
  camera:   {width: 640, height: 480, rate_hz: 10}
  detector: {rate_hz: 5}
  upload:   {rate_hz: 1}

policy: {initial: policies/base.rego, size_kb: 30}

params: {}

timeline:                          # in order; at = earliest start, seconds after the health gates
  - {at: 0,   do: takeoff, groups: all, alt: 20}
  - {at: 30,  do: mission, group: survey, plan: missions/survey-area.plan}
  - {at: 60,  do: policy_push, via: bundle, file: policies/relay-no-cloud.rego, to: [drones, cloud]}
  - {at: 120, do: set_link, link: uav_edge, loss: 10%}
  - {at: 180, do: deploy, service: detector, group: relay}
  - {at: 240, do: land, groups: all}
  - {at: 300, do: end}

measure:
  repeat: 5
  retries: 2
  metrics: [policy_propagation, upload_rtt, authz_time, peer_call_rtt, detector_fps, rtf]
  collect: [envoy_stats, opa_decisions, container_logs]

sweep:
  product:
    groups.survey.size: [2, 4, 8]
    links.uav_edge.loss: [0%, 1%, 5%]
    policy.size_kb: [3, 30, 300]
  exclude:
    - {groups.survey.size: 8, policy.size_kb: 300}
```

At 60 s the policy forbids the relay group to upload to the cloud. The
interesting number is how long each drone and the cloud take to enforce it.
At 180 s the detector is plugged into the relay group. The relay drones run
on the x86 sim host, so they get the CPU variant (D18).

Patterns that groups can express:
- **Compare targets:** two equal groups, one with `send_to: edge`, one with
  `send_to: cloud`.
- **Pipeline:** one group produces, another consumes and forwards
  (`callers`), as above.
- **Shared mission:** groups split an area, each with its own mission plan.
- **Changing groups:** `move`, `join`, `leave` events, after the identity
  work (design sketch step 4).

### 3.2 Site

```yaml
# experiments/sites/lab.yml (committed; no secrets)
apiVersion: sagely/v1alpha1
kind: Site
metadata: {name: lab}

hosts:
  ws1:
    docker: unix:///var/run/docker.sock
    arch: amd64
    profile: x86-igpu
    roles: [gazebo, airframes, companions, ground]
    max_drones: 8
  agx-orin-1:
    docker: ssh://agx-orin-1       # user and address in lab.local.yml
    arch: arm64
    profile: agx-orin
    labels: [jetson]
    roles: [companions]
    max_drones: 4
  orin-nano-1:
    docker: ssh://orin-nano-1
    arch: arm64
    profile: orin-nano
    labels: [jetson]
    roles: [companions]
    max_drones: 1
  edge1:
    ssh: edge1
    arch: amd64
    roles: [edge]

network:
  manager: ws1                     # Docker swarm manager (D13)
  lan_mbit: 1000
  sim_net:   {subnet: 10.42.0.0/16}
  swarm_net: {subnet: 10.43.0.0/16, encrypted: false}   # N5
  pod_nets:  {pattern: 10.44.N.0/24}
  link_nets: {pattern: 10.45.N.0/24}                     # D14

ground: {host: ws1}

clusters:
  edge:
    provider: k3s
    nodes: [edge1]
    gateway: {port: 443}
  cloud:
    provider: cpouta
    repo: ../cPouta-to-k3s         # called as a tool; its input.yml stays the source of truth
    set: {k3s.workers.number: 3}
    gateway: {port: 443}
```

```yaml
# experiments/sites/lab.local.yml (gitignored)
hosts:
  agx-orin-1:  {docker: "ssh://<user>@<address>"}
  orin-nano-1: {docker: "ssh://<user>@<address>"}
  edge1:       {ssh: "<user>@<address>"}
clusters:
  cloud: {allow_from: "<public address of the lab>/32"}
```

```yaml
# experiments/sites/laptop.yml: one machine
apiVersion: sagely/v1alpha1
kind: Site
metadata: {name: laptop}
hosts:
  local:
    docker: unix:///var/run/docker.sock
    arch: amd64
    profile: x86-igpu
    roles: [gazebo, airframes, companions, ground, edge]
    max_drones: 4
clusters:
  edge: {provider: kind, nodes: [local]}
```

- The local file is merged on top: mappings merge, lists are replaced.
  cPouta-to-k3s gets the same effect by reading two files into one struct.
- **Placement.** `companion: with_airframe` puts the whole drone on the sim
  host. `companion: {labels: [jetson]}` picks hosts that have this label and
  the role `companions`, in file order, up to `max_drones` each. The
  scenario names a label, not a machine, so it stays portable.
- `plan` stops with a clear message when a site cannot run a scenario. For
  example, `survey-edge-cloud` on `laptop` fails: there is no `jetson` host
  and no `cloud` cluster.

### 3.3 Sweep

- `product`: every combination of the listed values.
- `cases`: values that change together, such as delay, jitter and loss of
  one link profile. Each case multiplies the product.
- `exclude`: combinations to skip.
- Keys are dotted paths into the scenario. A sweep cannot change the site.

The example has 3 × 3 × 3 = 27 combinations, minus 3 excluded: 24 points.
With `repeat: 5` that is 120 runs. At about 7 minutes per run (5 minutes of
timeline, plus setup and collection) the sweep takes about 14 hours. `plan`
prints this before anything starts.

Order of runs:
- The runner orders runs by the cost of a change. Cluster apps change least
  often (redeploy), then the fleet (recreate drones), then the policy (one
  push), then the links (one `tc` call). `run_all_experiment.sh` does this by
  hand: it scales the services in the outer loop and changes the policy size
  in the inner loop.
- Within one deployment the runner shuffles the runs with the seed. Then a
  slow drift (a Jetson heating up, busy neighbours in the cloud) does not look
  like an effect of a parameter.

### 3.4 Timeline events

Events run in order. `at` is the earliest start, in seconds after all health
gates pass. An event without `at` starts when the one before it is done.
`wait: true` blocks until the event finishes.

| Event | What it does | Needs design-sketch step |
|---|---|---|
| `takeoff`, `land` | MAVLink commands through the ground bridge | 1 |
| `mission` | upload a QGC plan to a group | 1 |
| `policy_push` | push a policy to drones and/or clusters. `via`: `configmap`, `bundle` or `mavlink_ftp`. `count`, `every` and `alternate` give the ICWS loops. | Plan A phase 0 |
| `set_link` | change the netem values of a link class | 1 |
| `deploy`, `remove` | plug a service in or out for a group (D18) | 2 |
| `fault` | stop a container or cut a link (registry down, edge down) | 3 |
| `join`, `leave` | add or remove drones while running | 4 |
| `move` | move a drone to another group | 4 |
| `wait` | wait for a condition, for example `until: all_airborne` | 1 |
| `end` | stop measuring | 0 |

`via` is a research variable in itself: the same push through a ConfigMap,
through OPA bundle polling, or over MAVLink FTP.

PX4 follows the simulation clock, and the timeline follows wall time (design
sketch 8.3, item 5). The runner logs the real-time factor and marks the run
invalid if it falls below `world.rtf_min`.

### 3.5 Metrics

| Metric | Definition | Measured at |
|---|---|---|
| `policy_propagation` | time from the push to the first decision with the new bundle revision, per OPA | OPA decision logs, which carry the bundle revision |
| `transfer_time` | MAVLink FTP transfer of a policy (ICWS) | `send_FTP_px4.py` |
| `upload_rtt` | round trip of `POST /detections` | client service |
| `authz_time` | time Envoy waits for OPA | Envoy stats: `upstream_rq_time` of the OPA cluster |
| `peer_call_rtt` | round trip of a drone-to-drone call (D17) | Envoy stats of the caller's `peer_*` clusters |
| `detector_fps`, `detector_latency` | per drone | detector `/metrics` |
| `rtf` | real-time factor | `gz topic -e -t /world/<world>/stats` |

Prefer times that one host measures (round trips). One-way times across hosts
depend on clock sync. Run chrony on all hosts. The lock file records each
host's offset (`chronyc tracking`), so the error is known.

## 4. Pipeline

```
swarmctl plan   <scenario> [--site <site>]   validate, expand, place, allocate, check; no side effects
swarmctl up     <scenario>                   create what the site lacks: clusters, swarm and overlays, ground
swarmctl run    <scenario> [--only <run_id>] for each run: render, deploy, wait, timeline, collect, reset
swarmctl down   <scenario> [--clusters]      remove the fleets; with --clusters also delete the clusters
swarmctl report <scenario>                   index.csv and plots
```

Two phases, as in cPouta-to-k3s:

```
phase 1: needs no outputs                    phase 2: needs the outputs of `up`
----------------------------------------     ---------------------------------------------
scenario + site + site.local                 outputs.json, written by `up`:
 -> validate (pydantic)                        cloud: master_floating_ip (terraform output -json)
 -> expand the sweep into runs                 edge, cloud: kubeconfig, gateway address and port
 -> place drones on hosts                      swarm: node and network IDs
 -> allocate sysids and addresses            -> render for each run:
 -> check capacity, estimate time                compose file per drone (inline configs, D13)
 -> render infrastructure inputs:                Envoy upstreams for edge and cloud
      cPouta-to-k3s input, k3s flags,            OPA data and identity data
      overlay commands                           cluster manifests: apps, replicas, RequestAuthentication
                                                 tc commands per link class
```

- **Lifetimes differ.** Clusters live for the whole sweep: creating the
  cPouta cluster takes many minutes and uses billing units. The ground lives
  across runs. Drones are recreated per run, or kept when only link or policy
  values change.
- **Allocation is deterministic.** Drones are numbered in group order, sysid
  *n* from 101. The addresses follow the design sketch (4.2 and D14):
  `10.42.0.n`, `10.43.0.n`, `10.44.n.0/24`, `10.45.n.0/24`.

`plan` checks, before anything is created:
- drones per host ≤ `max_drones`;
- camera traffic that crosses the LAN stays below about 70 % of `lan_mbit`
  on every host (74 Mbit/s per 640×480 camera at 10 Hz);
- every image exists for the host's architecture
  (`docker buildx imagetools inspect`);
- every service has a variant for the host's profile (D18);
- every `send_to` and every `clusters` key names a cluster of the site; every
  `callers` entry names a group;
- every sweep path exists;
- the time estimate.

## 5. Results and the lock file

```
experiments/results/<scenario>/
  index.csv                      one row per run: run_id, parameters, status, summary values
  <run_id>/
    resolved.yml                 the lock (below)
    metrics.csv                  run_id, t_wall_ns, host, drone, group, metric, value, unit
    logs/<host>/<container>.log
    envoy/<drone>.stats.json
    opa/<drone>.decisions.jsonl
```

`resolved.yml` holds: the full scenario after the sweep overrides; the site
without private values; `versions.env`; image digests; the git commit and
whether the tree was dirty; host facts (arch, kernel, GPU, JetPack);
allocations; endpoints; clock offsets; the seed; start and end times. It
stores names of credentials, never values.

- `metrics.csv` has one row per sample. Plots group by any column of
  `index.csv`, so no script has to parse folder names.
- For the old ICWS plots, `measure.layout` can also write the old file names
  (section 6).
- A run that fails a health gate, or falls below `rtf_min`, is marked
  `invalid` and retried up to `measure.retries` times. It never mixes with
  good data.

## 6. The ICWS 2025 experiments as scenarios

A good first test of the template: it must be able to express the old
experiments.

**Policy transfer to drones over MAVLink FTP**
(`experiments/ICWS2025/policy_drone_test/results/`). The folder names give
the grid: receive mode (fast, slow) × drones (1, 3) × policy size (3, 10,
30 KB) × link (none, or 100 ms ± 20 ms with 1, 5 or 10 % loss), with 100
transfers each. That is 2 × 2 × 3 × 4 = 48 points.

```yaml
# experiments/scenarios/icws2025-drone-ftp.yml
apiVersion: sagely/v1alpha1
kind: Scenario
metadata: {name: icws2025-drone-ftp, seed: 1}
site: laptop
groups:
  g0: {size: 1, model: x500, companion: with_airframe, services: []}
links:
  uav_ground: {delay: 0ms, jitter: 0ms, loss: 0%}
policy: {size_kb: 3}
params: {receive: fast}            # not found in the code; kept as a plain parameter
timeline:
  - {do: policy_push, via: mavlink_ftp, to: [drones], count: 100, wait: true}
  - {do: end}
measure:
  metrics: [transfer_time]
  layout: "{params.receive}_receive/{groups.g0.size}_drone/{policy.size_kb}kb/latency_100_{links.uav_ground.delay}_{links.uav_ground.jitter}_variable_{links.uav_ground.loss}.csv"
sweep:
  product:
    params.receive: [fast, slow]
    groups.g0.size: [1, 3]
    policy.size_kb: [3, 10, 30]
  cases:
    - {links.uav_ground: {delay: 0ms, jitter: 0ms, loss: 0%}}
    - {links.uav_ground: {delay: 100ms, jitter: 20ms, loss: 1%}}
    - {links.uav_ground: {delay: 100ms, jitter: 20ms, loss: 5%}}
    - {links.uav_ground: {delay: 100ms, jitter: 20ms, loss: 10%}}
```

**Policy push in the cluster** (`experiments/ICWS2025/run_all_experiment.sh`):
4, 12 or 40 services (1, 3 or 10 replicas of four deployments) × policy size
3, 30 or 300 KB. Each point does 1000 pushes, alternating two policies: 9
points.

```yaml
# experiments/scenarios/icws2025-cluster-push.yml
apiVersion: sagely/v1alpha1
kind: Scenario
metadata: {name: icws2025-cluster-push, seed: 1}
site: laptop
groups: {}                         # no drones
clusters:
  edge:
    apps: {object_classification: {replicas: 1}}   # 4 deployments: 4, 12 or 40 services
    kubelet: {sync_frequency: 0.5s}                # (check) the "0.5" of run_experiment.py
policy: {size_kb: 3}
timeline:
  - do: policy_push
    via: configmap
    to: [edge]
    alternate: ["policy/rego_{policy.size_kb}kb_1.rego", "policy/rego_{policy.size_kb}kb_2.rego"]
    count: 1000
    wait: true
  - {do: end}
measure:
  metrics: [policy_propagation]
sweep:
  product:
    clusters.edge.apps.object_classification.replicas: [1, 3, 10]
    policy.size_kb: [3, 30, 300]
```

What the old scripts do, and what the runner changes:
- `run_experiment.py` replaces the ConfigMap `opa-policy` (`:137`), takes the
  start time after `kubectl replace` returns (`:141-143`), and then polls
  `kubectl logs --tail=5` of every OPA sidecar every 0.1 s (`:42,63`). So the
  number is ConfigMap propagation plus OPA reload, plus up to 0.1 s of polling
  and the time of the `kubectl` call. The runner can use the decision log's
  own timestamp instead, as long as the clocks agree.
- The script passes `0.5` as `sync_kubelet`, but uses it only in file names
  (`:57,160`). With ConfigMap pushes, the kubelet's sync period decides most
  of the delay. So the scenario makes it a real cluster setting *(check what
  0.5 was)*.
- The scripts wait with `sleep 30` and `sleep 180`. The runner waits until the
  pods are ready and every OPA reports the expected policy.

## 7. Edge and cloud clusters

**Edge.**
- `provider: k3s` on a LAN host, with the same versions as the cloud (D15).
- `provider: kind` only for work on one host. Its gateway, like minikube's
  `192.168.49.2`, is reachable only from that host unless ports are mapped
  (design sketch 8.3, item 7).
- The AGX Orin can be the edge node. k3s and Istio have arm64 builds; OPA
  needs `-istio-static`. Cilium on the Jetson kernel is untested *(check)*.
  Edge and cloud hardware then differ, and the lock records it.

**Cloud: the cPouta adapter.**
1. Render the cPouta-to-k3s input from the site (`set:` overrides, such as
   the worker count). Add flags to cPouta-to-k3s for the input files and the
   output folder, so the adapter does not edit that repo's files.
2. You `source` the OpenStack RC file yourself. The runner never reads it.
3. Run its steps: render, network scripts, `terraform apply`, inventory, k3s,
   Cilium.
4. Read `terraform output -json` (`master_floating_ip`, private IPs) and fetch
   the kubeconfig. Install Istio (`ISTIO_VERSION`) and the apps.
5. Write `outputs.json` for phase 2.

Things to watch on the cloud side:
- **Traefik holds ports 80 and 443.** k3s ServiceLB serves each
  LoadBalancer service with pods that bind its ports as host ports. If no
  node has a port free, the service stays `Pending`, and the packaged Traefik
  already takes 80 and 443 (k3s docs). If Istio's gateway should use these ports, add `--disable=traefik`
  to `extra_server_args` (`input.yml:51`), or give the gateway other ports.
- **Firewall.** Open only the gateway port, only from the lab's public
  address (`allow_from`). cPouta-to-k3s uses only the first source range of a
  rule, and only TCP (appendix).
- **TLS.** Drone tokens cross the internet to cPouta, so the gateway must use
  HTTPS. The CA comes from the ground; its path goes in the site file.
- **Push, not pull** (D16): inline JWKS, and signed bundles from a place the
  cloud can reach.
- **Cilium with Istio.** If Istio's CNI plugin is used, Cilium needs
  `cni.exclusive=false`. With kube-proxy replacement it also needs
  `socketLB.hostNamespaceOnly=true` (Cilium docs). cPouta-to-k3s runs a plain
  `cilium install --version …` (`setup_network.sh.tmpl:72`) and keeps
  kube-proxy, so only the first can apply.
- **One cluster per project.** Some names are fixed (`k3s_sg`, `k3s_key`,
  `k3s-master-<i>`). A second cluster in the same cPouta project collides at
  least on the key pair.
- **The WAN is real.** The path to cPouta already has delay. Record a ping
  baseline in every run, and add netem on top only on purpose
  (`links.uav_cloud`).

## 8. Other pitfalls

1. **Where netem goes.** Only on uplinks; never on `sim_net` or `link_<n>`
   (N4). netem shapes only outgoing traffic. For a link class, the runner
   shapes both ends, or one end in both directions (with an IFB device for
   the incoming side). Between two Jetsons (`uav_uav`) this needs netem on
   the Jetsons (N5).
2. **Several link classes on one interface.** Envoy's `swarm_net` interface
   carries `uav_uav`, `uav_ground` and `uav_edge` traffic. Use a `prio`
   qdisc with `u32` filters on the destination subnet, and one netem per
   class. The runner renders these commands.
3. **Real-time factor.** Many drones on one sim host hit this limit first.
   Runs below `rtf_min` are invalid.
4. **Sweep size.** 120 runs take about 14 hours (section 3.3). Try a new
   scenario first with `repeat: 1` and only the end values of each axis.
5. **Secrets.** `*.local.yml`, the OpenStack RC file and Terraform state
   never go into `resolved.yml` or the results.

## 9. Work order

| Step | What | Done when |
|---|---|---|
| S1 | Schema (pydantic, `extra="forbid"`), loader with the `.local.yml` overlay, sweep expansion, placement, allocation, checks: `swarmctl plan`. Export the JSON Schema. Unit tests. | `plan` expands `icws2025-drone-ftp` to 48 points and `icws2025-cluster-push` to 9, places `survey-edge-cloud` on `lab`, and rejects a misspelled key with its path. No Docker needed. |
| S2 | Render: feed the plan into the per-drone rendering of `generate_configs.py` instead of `InputConfig`. | Today's four-drone setup renders from a scenario file, with the same output as now. |
| S3 | Runner on one host: `up`, health gates, the events `takeoff`, `policy_push`, `set_link` and `end`, `collect`, `down`, `resolved.yml`. | `icws2025-drone-ftp` runs from start to end on one host. |
| S4 | Edge provider (k3s on a LAN host) and cluster apps. | `icws2025-cluster-push` runs all 9 points. |
| S5 | Cloud provider: the cPouta adapter, after the fixes in the appendix. | In one run, one group sends to the edge and one to the cloud. |
| S6 | Several hosts and Jetsons (D13, D14): Docker contexts, `link_<n>` overlays. | `survey-edge-cloud` runs with one Jetson. |

How this fits the design-sketch work order: S1 and S2 can run in parallel
with step 0. S3 can first drive today's setup, and moves to the new drone
unit after step 1. S6 needs step 3.

## 10. Open questions

1. Can cPouta-to-k3s change? The adapter is simpler with input and output
   flags there.
2. What did `0.5` (`sync_kubelet`) and fast or slow receive mean in the ICWS
   runs? Until we know, the template keeps them as plain parameters.
3. Which machine is the edge: a LAN PC or the AGX Orin?
4. Which metrics matter most for the next paper? That decides which
   collectors come first.

## Appendix: cPouta-to-k3s, things seen while reading (`f395680`)

| Where | What | Fix |
|---|---|---|
| `input.yml:50` | k3s `v1.33.0+k3s1`: Kubernetes 1.33 is end-of-life since 2026-06-28, and `.0` is its first patch | `v1.36.x` (D15) |
| `input.yml:51` | no `--disable=traefik` | add it if Istio's gateway uses 80 and 443 |
| `src/tmpls/terraform/main.tf.tmpl:86-91` | the bastion, created when `bastion.name` is empty, has `image_name` and `flavor_name` swapped and hard-coded. The input's bastion image and flavor are ignored. | use the input values |
| `main.tf.tmpl:45` | every external rule is TCP | add a protocol to the rule input |
| `main.tf.tmpl:53,62` | only the first entry of `source_ranges` is used | one rule per range |
| `main.tf.tmpl:35,70,89,126,159` | fixed names (`k3s_sg`, `k3s_key`, `bastion`, `k3s-master-<i>`, `k3s-worker-<i>`); the `name` fields of the input are not used | take names from the input, or add a prefix |
| `main.tf.tmpl:102,139` | the floating IP pool is hard-coded to `public` (right for cPouta today) | take it from `neutron_router.external_network.name` |
| `README.md:143-144,178-179,253` | `./output/script/...`, but files are written under `src/output/` (`main.go:18,54,64`) | fix the paths |
| `setup_network.sh.tmpl:57` | the Cilium CLI version comes from `main/stable.txt`, so it is not pinned | pin the CLI too |
