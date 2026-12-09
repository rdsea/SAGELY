# Infrastructure: the clusters

| File | What it is |
|---|---|
| `input.yml` | the clusters, and how the ground reaches each one (section 1) |
| `input.local.yml` | gitignored: the lab's addresses |
| `k3s.yaml` | gitignored: the cloud's kubeconfig (section 2) |
| `edge/` | Ansible: the GCS machine and the edge cluster (section 3) |
| `platform.yml` | Ansible: Istio and the SAGELY platform on one cluster (section 5) |
| `deploy_istio.sh` | `platform.yml` on the cluster of your kubeconfig (kind, minikube) |
| `kind-config.yaml`, `Tiltfile` | the local setups of the top README |

A kubeconfig holds the cluster's admin key. Keep it in this folder, where git
ignores it, with mode 600. Never commit it or paste it.

## 1. The cluster information: `input.yml`

Each cluster of the infra files (`experiments/infra/`) has an entry. It is one
of two kinds:

- **A k3s cluster** has a kubeconfig. The ground's uplink calls the
  kubeconfig's server address, port 80: Istio's ingress gateway.
- **Containers on one machine** (no Kubernetes) have `provider: docker` and
  the machine's address.

| Key | Meaning |
|---|---|
| `provider` | `cpouta` (cPouta-to-k3s), `lan` (`edge/`), `kind`, or `docker` |
| `kubeconfig` | the kubeconfig's path, from this folder; not for `docker` |
| `address` | the gateway's address; default: the kubeconfig's server |
| `port` | the gateway's plain-HTTP port; default 80 |
| `network` | a Docker network that the ground joins to reach the gateway, e.g. `minikube` |

Write the lab's addresses into `input.local.yml`, not into `input.yml`. It may
hold only `clusters.<name>.address`. An edge of containers on one machine:

```yaml
# infrastructure/input.yml
clusters:
  edge: {provider: docker, port: 8000}
  cloud: {provider: cpouta, kubeconfig: k3s.yaml}
```

```yaml
# infrastructure/input.local.yml (gitignored)
clusters:
  edge: {address: 192.168.1.50}
```

What `swarmctl` does with it:

- `plan` checks that each cluster of the infra file is here. It checks
  `input.local.yml` too, and says when a `docker` cluster has no address yet.
  A `docker` cluster has `workers: 0` in the infra file. Addresses never go
  into `placement.yml`.
- `generate` takes each cluster's gateway from the `input.yml` that plan read.
  The address comes from `input.local.yml`, else from `input.yml`, else from
  the kubeconfig's server. `--gateway` on the command line wins over all of
  them. From a kubeconfig, it reads only the server's address, and it never
  prints the file. If a kubeconfig does not exist yet, it warns: build the
  cluster first.

## 2. The cloud: cPouta-to-k3s

The sibling repo cPouta-to-k3s builds it: k3s v1.33.0+k3s1 and Cilium 1.18.0.
Copy its kubeconfig to `infrastructure/k3s.yaml`.

k3s runs Traefik there, and Traefik holds ports 80 and 443, so Istio's gateway
cannot have them. Turn Traefik off before `platform.yml`:

1. In cPouta-to-k3s's `input.yml`, add `--disable=traefik` to
   `extra_server_args`.
2. Run its k3s step again (`ansible-playbook k3s.orchestration.site -i
   k3s_inventory.yml`).
3. Check: `KUBECONFIG=infrastructure/k3s.yaml kubectl -n kube-system get
   service traefik` finds nothing. If Traefik is still there:
   `kubectl -n kube-system delete helmchart traefik traefik-crd`.

`platform.yml` stops while Traefik is there.

Until then, Traefik is useful: on port 80 it is the gateway of the object
classification app (overlay `sagely-cloud-k3s` in its repo;
[run guide](../doc/20261202-guide-run-lab.md), section 5). Port 80 answers
on the cloud (tested on 2026-12-01).

When cPouta-to-k3s moves into this repo, it goes into `infrastructure/cpouta/`.
Its own `input.yml` and `input.local.yml` (which hold secrets) must not mix
with the ones here.

## 3. The edge: Ansible (`edge/`)

| Playbook | What it does |
|---|---|
| `base.yml` | Docker and Compose on the GCS machine (skips a machine that has them) |
| `k3s.yml` | k3s with Cilium on the edge machines; writes `edge/k3s.yaml` |
| `site.yml` | `base.yml`, then `k3s.yml` |
| `ground.yml` | after `generate`: copies the ground's files and starts them |

The edge has the cloud's versions (k3s v1.33.0+k3s1, Cilium 1.18.0), without
Traefik. It has its own address ranges, because the defaults clash with
SAGELY's Docker networks on the same machine:

| Range | Default | Edge |
|---|---|---|
| k3s pods | 10.42.0.0/16 (= sim_net) | 10.52.0.0/16 |
| k3s services | 10.43.0.0/16 (= swarm_net) | 10.53.0.0/16 |
| Cilium's pod pool | 10.0.0.0/8 (all of them) | 10.52.0.0/16 |

These ranges are hard to change once the cluster runs.

Steps, from the repo's folder:

1. Install Ansible (ansible-core 2.19 or newer, with `netaddr` in its Python),
   then the collections:

       ansible-galaxy collection install -r infrastructure/edge/requirements.yml

2. Write the inventory. Name each machine as in the site file, so that
   `networks.sh` finds it. You need SSH access with a key, and sudo.

       cp infrastructure/edge/inventory.example.yml infrastructure/edge/inventory.local.yml

3. Build. Add `-K` if sudo asks for a password.

       ansible-playbook -i infrastructure/edge/inventory.local.yml infrastructure/edge/site.yml
       KUBECONFIG=infrastructure/edge/k3s.yaml kubectl get nodes

4. Istio and the platform: `ansible-playbook infrastructure/platform.yml -e cluster=edge`.
5. `./swarmctl plan` and `./swarmctl generate` (the machines guide), then the ground:

       ansible-playbook -i infrastructure/edge/inventory.local.yml infrastructure/edge/ground.yml -e build=build/lab

Notes:

- An infra file's `workers: N` for the edge means N machines in the
  inventory's `agent` group. `plan` does not check this.
- With ufw on, k3s-ansible opens k3s's ports and the edge's two ranges. With
  more than one machine, also open Cilium's health port, 4240/tcp, between them.
- Docker and k3s can share the GCS machine: k3s has its own containerd.
- On a Jetson (arm64), k3s, Cilium and the tools have arm64 builds. But Cilium
  needs eBPF features that a Jetson kernel may lack. OPA's `-istio` image is
  amd64 only (`-istio-static` has arm64; design sketch, version table), and
  the SAGELY images (`hongtringuyen/...`) may be amd64 only. Not tested.
- To fetch the kubeconfig again, delete `edge/k3s.yaml` and run `k3s.yml` again.

## 4. An edge of plain containers (`provider: docker`)

This edge has no Kubernetes, so neither `k3s.yml` nor `platform.yml` applies.
Start its containers on the machine yourself. Give the machine's address in
`input.local.yml`, and the gateway's port in `input.yml` (section 1).

## 5. Istio and the platform: `platform.yml`

    ansible-playbook infrastructure/platform.yml -e cluster=cloud
    ansible-playbook infrastructure/platform.yml -e cluster=edge -e apps=applications/object_classification/deployment/edge

It runs on this machine, and changes only the cluster that you name:

1. It downloads kubectl v1.33.13 and istioctl 1.32.0 into `.platform/bin/`
   (gitignored), and checks their checksums. Istio 1.32 is the design
   sketch's version (D15); it supports Kubernetes 1.33 to 1.37.
2. It stops if Traefik is there (section 2).
3. `istioctl install` with SAGELY's mesh settings (`external_provider.yml`:
   tracing to Jaeger, OPA as the authorizer).
4. A new certificate for the OPA admission webhook. The certificate in
   `opa_controller.yml` expired on 2025-11-22, and the webhook fails closed:
   with it, no pod could start in namespace `default`. Each cluster gets its
   own CA and certificate in `.platform/<cluster>/` (gitignored, mode 700).
   They last 3 years; to renew them, delete that folder and run again.
5. The manifests of the old `deploy_istio.sh`, in its order: OPA, Jaeger,
   tracing, Prometheus, the platform's services in `platform-context`, the
   gateway and the routes. With `-e apps=DIR`, the application too.
6. It shows the gateway's service.

You can run it again at any time. `--tags tools,certs` runs only steps 1 and 4,
without the cluster.

The platform's images are not pinned (`openpolicyagent/opa:latest`,
`hongtringuyen/service_discovery`, `hongtringuyen/context_management`), so
two clusters may run different versions.

## 6. What has been tested

- Tested: all playbooks pass `ansible-playbook --syntax-check` with the pinned
  collections. `platform.yml --tags tools,certs` ran on the workstation: the
  downloads matched their checksums, and the certificate passed a TLS check
  with the webhook's name. A second run changed nothing. The `swarmctl` side
  has unit tests.
- Not run yet: no cluster or machine was changed. `base.yml`, `k3s.yml`,
  `ground.yml`, and the cluster steps of `platform.yml` wait for their first
  run on the lab.
