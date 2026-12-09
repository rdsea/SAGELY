## Instruction

- For the ICWS experiments, we config a parameter from k8s, particularly `kind` to speed up the syncFrequency among k8s agents

```yaml
syncFrequency: 0.5s
```

## Experiment files

What they mean: [scenario template](../doc/20261129-scenario-template.md) (section 3).
The code that reads them: [S1 plan](../doc/20261130-plan-scenario-input.md) and
[ground services plan](../doc/20261130-plan-ground-services.md) (steps W1 to W3).

| Folder | `kind` | Holds |
|---|---|---|
| `infra/` | `Infra` | what exists: groups of drones, clusters, links |
| `deployments/` | `ServiceDeployment` | what runs on it: services, apps, parameters, policy |
| `sites/` | `Site` | the machines of one lab. `<site>.local.yml` is gitignored and holds only `hosts.<host>.docker` and `hosts.<host>.nic` |
| `policies/` | | Rego policies; a deployment names its drones' first policy in `policy.initial` |
| `schema/` | | JSON Schema for editors, written by `./swarmctl schema` |
| `scenarios/` | `Scenario` | later, with the experiment part |

From the repository root:

```
./swarmctl check experiments/infra/*.yml experiments/deployments/*.yml experiments/sites/*.yml
./swarmctl plan ground-edge-cloud --deployment edge-then-cloud --site lab --out build/lab
./swarmctl generate build/lab/placement.yml --images DIR
./swarmctl plan ground-cloud --deployment cloud-only --site lab-gcs --out build/lab-gcs
./swarmctl plan ground-cloud --deployment cloud-only --site lab-3pc --out build/lab-3pc
./swarmctl schema            # after a change to swarm_simulation/scenario/schema.py
swarm_simulation/.venv/bin/python -m pytest swarm_simulation/tests/scenario
```

- `plan` checks an infra, a deployment and a site together. It places each
  drone on the site's hosts and gives it its number (from 101), addresses and
  ports. The infra's group `size` says how many drones there are; a host's
  `max_drones` is the most of them that it runs (hosts with the role
  airframes or companions, filled in file order). `--out DIR` writes `DIR/placement.yml`, which the generator reads.
  Files are given by path or by name; the site `local` (this machine, at most
  4 drones) is built in and is the default.
- `generate` reads `placement.yml` and writes, next to it (or into `--out`),
  the files that run it: one compose project per drone, the ground project
  (`uplink` and `gcs_router`), `networks.sh`, `gazebo.sh`, `shared/` (what the
  drones mount, with the images), and a `README.md` with the commands, host
  by host. The folder needs no repo, so you can copy it to any host. The clusters' gateways come from
  `infrastructure/input.yml`: a kubeconfig, or an address
  ([infrastructure/README.md](../infrastructure/README.md)). Options give the
  rest: `--images` (the `.jpg` files that the clients upload), `--gateway
  CLUSTER=URL` (a gateway that `input.yml` does not give, e.g. minikube's),
  and `--uplink-network NAME` (a Docker network that the ground joins to reach
  a gateway, e.g. `minikube`).
- To run it on your machines (a GPU machine, a GCS machine, the clusters),
  follow the [machines guide](../doc/20261201-guide-machines.md). For the
  current machines (site `lab-3pc`: Gazebo on gpu1, the drones on ws1, the
  GCS services on ground1; `sim_net` and `swarm_net` are Docker swarm
  overlays, D13), or for only two machines (site `lab-gcs`), and the app on
  the cloud, follow the [run guide](../doc/20261202-guide-run-lab.md).
- Errors read `error: file:line: path: message`. Unknown keys are errors.
- A file's `metadata.name` equals its file name, and a file in `infra/`,
  `deployments/` or `sites/` has that folder's `kind`.
- Write units as `tc` does: `20ms`, `1%`, `20mbit`. `20mbps` is an error,
  because `tc` reads it as megabytes per second.
- PyYAML reads YAML 1.1: `no`, `off` and `yes` are booleans, and `1:30` is 90.
  Quote such values (`name: "no"`); unquoted, the checks reject them.
- The docs show these files. A test checks that every YAML block in `doc/`
  whose first line names a file here is equal to that file.
