# SAGELY - A Framework for Swarm-Edge Policy Coordination and Optimization


SAGELY is a framework for context-aware, holistic service policy enforcement across the swarm-edge continuum. It enables the definition and enforcement of policies for services running on drones and edge servers, taking into account the dynamic context of the swarm.

![SAGELY framework](doc/20250711-ICWS-framework.svg)
=======
- Using this framework to extend further:
  - A swarm-edge-cloud continuum service-based application (SESA)
  - Policy-oriented development, such as policy generation and policy conflict resolution
  - UAV swarm coordination along with monitoring

## Start here

For the testbed (a GPU machine for Gazebo, a GCS PC, the edge and the cloud),
read [the start guide](doc/20261201-guide-start.md) first. It gives the order
of the work and the files you change. For the whole picture on one page (how we declare
the infrastructure, deploy the services on it, and define and deploy their
policies), read [the overview](doc/20261207-overview.md).

## Components and  Features

SAGELY includes:

- **[Swarm Simulation](./swarm_simulation/)**: We utilize the Software-In-The-Loop (SITL) simulator concept to simulate a swarm of drones using [Gazebo](https://github.com/gazebosim/gz-sim), [PX4](https://github.com/PX4/PX4-Autopilot), and Robot Operating System (ROS) version 2 Jazzy. It allows for the creation of a network of drones, each with its own set of services.
  - **Swarm Generation Utility**: `./swarmctl` places the drones of an infra file (`experiments/infra/`) and the services of a deployment file (`experiments/deployments/`) on a site's machines (`swarmctl plan`), then writes the `docker compose` projects that run them (`swarmctl generate`): one per drone, and one for the ground services. See [experiments/README.md](./experiments/README.md).
  - >TODO: Decouple etcd consensus and ros2-based application

- **[SAGELY Framework](./src/sagely/)**: responsible for policy management and enforcement. It consists of the following services:
    - **Service Discovery**: Keeps track of the heartbeat of all drones and stores their information in the Context Management service to decide the crash-failure detection if the long silence happens.

    - **Context Management**: A duckDB-based database that continuously stores status and interacts with the drones to maintain their context or status of the tasks which also support to deliver the current progress to incoming drones.
    - **Policy Controlplane**:
        - **Policy Planner**: Creates policies to satisfy the changes from the Context Management service.
        - **Policy Coordinator**: Decides on the devices/containers to which the policies should be applied.
        - **Policy Change Management**: Sends and applies policies to the OPA (Open Policy Agent) instances running on the drones and edge servers.
        - >TODO: Connection among policy_controlplane services not yet finished
     
- **[Applications](./applications/object_classification)**: An example application that demonstrates the use of the SAGELY framework. It includes the necessary infrastructure to set up an edge cluster.


## SAGELY Deployment 
### Prerequisites

- [Docker](https.docs.docker.com/get-docker/)
- [Kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation)
- [istioctl](https://istio.io/latest/docs/setup/additional-setup/download-istio-release/)
- [Tilt](https://docs.tilt.dev/install.html)
- [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl/)
- [Python](https://www.python.org/downloads/)
- [Ansible](https://docs.ansible.com/ansible/latest/installation_guide/) (ansible-core 2.19 or newer), for `infrastructure/deploy_istio.sh` and the testbed's clusters

### Application 
  Let use our example [object_classification](https://github.com/rdsea/object_classification_v2.git), but you may need to take a look on the README of the application to create `onnx_model` and copy to the `applications/object_classification/src/inference/`
  ```bash
  cd applications
  git clone -b drone_app https://github.com/rdsea/object_classification_v2.git object_classification
  ```

### SAGELY Edge Cluster
- K8s deploy and (basic deployment)
  **Create the edge cluster and deploy the application:**


### Deployments

There are two ways to set up the environment:

#### For a full-fledged experiment (recommended):

   This method uses `kind` to create a Kubernetes cluster and then deploys the application.

   ```bash
   kind create cluster --config ./infrastructure/kind-config.yaml
   ./infrastructure/deploy_istio.sh
   cd ./applications/object_classification/deployment/edge/
   ./apply.sh
   ```

   `deploy_istio.sh` runs `infrastructure/platform.yml` (Ansible) on the cluster of your kubeconfig: Istio 1.32, then the SAGELY platform, with a new OPA webhook certificate. For the testbed's clusters (the cloud on cPouta, the edge k3s), see [infrastructure/README.md](infrastructure/README.md).

#### For a quick local setup:

   This method uses `Tilt` to both create the edge cluster and deploy the application.

   ```bash
   cd infrastructure
   minikube start 
   tilt up
   ```


## Scenarios

### Reproduce the ICWS 2025 Experiment

To reproduce the experiment from our ICWS 2025 paper, navigate to the `experiments/ICWS2025` directory and run the `run_all_experiment.sh` script:

```bash
cd experiments/ICWS2025
./run_all_experiment.sh
```

This will create a new directory named `resultX` (where X is a number) and store the CSV results of the experiment in it.

## Advanced Usage

### Creating Swarm Simulation

1. **Build the drone container:**

   Build a docker-based container for ROS2-based drones. You can also use the pre-built image `hongtringuyen/client_drone_ros2_px4`.

   ```bash
   cd swarm_simulation/
   docker build -t hongtringuyen/client_drone_ros2_px4 -f Dockerfile .
   ```

2. **Create a network of drones:**

   - **Create the env:** `./swarmctl` runs with `swarm_simulation/.venv`:
     ```bash
     cd swarm_simulation && uv sync && cd ..
     ```

   - **Describe the swarm:** the drones in an infra file (`experiments/infra/`), their services in a deployment file (`experiments/deployments/`). The machines are a site (`experiments/sites/`); the built-in site `local` is this machine.
   - **Place it, and write the files that run it:**

     ```bash
     ./swarmctl plan ground-edge-cloud -d edge-then-cloud --out build/local
     ./swarmctl generate build/local/placement.yml --images <folder of .jpg images> \
       --gateway edge=http://192.168.49.2 --uplink-network minikube
     ```
     `--gateway` says where the ground's uplink forwards the drones' calls to a cluster (here: the minikube edge). On the lab, the gateways come from `infrastructure/input.yml` instead ([infrastructure/README.md](infrastructure/README.md)). `build/local/` then contains:
     - `drones/drone_<n>/`: one compose project per drone (PX4, the client, Envoy, OPA)
     - `ground/`: the ground's compose project (`uplink` to the clusters, `gcs_router` for MAVLink)
     - `networks.sh`, which creates the Docker networks
     - `README.md`, with the commands in order: networks, Gazebo, ground, drones, and checks

3. **Run it:** follow `build/local/README.md`. Gazebo runs on the host:

   ```bash
   python3 swarm_simulation/scripts/simulation-gazebo --world drones_world --gz_partition relay --gz_ip 10.42.255.1
   ```

### Policy Management

- **Change policy for services in the cluster:**

  ```bash
  cd src/sagely/policy_controlplane/policy_change_management/
  python src/apply_policy_cluster.py <rego_policy_path>
  ```
  - Here, we provide an example `policy_change_management/policy/policy_cluster.rego`

- **Change policy for the drones:**

  ```bash
  cd src/sagely/policy_controlplane/policy_change_management/
  python src/send_FTP_px4.py \
    --file-policy <rego_policy_path>  \
    --uav-config <folder of swarmctl generate>/policy_push.yaml \
    --runs <Number_of_runs>
  ```
  - `policy_push.yaml` lists each drone at its `sim_net` address (`udpout:10.42.0.<n>:14560`) and the port where the drone sends its result (`udp:0.0.0.0:<16000 + n>`). Run the sender on the drones' machine. `--uav NAME UAV_URL LOCAL_URL` gives one drone by hand.
  - Here, we provide two basic examples: `policy_change_management/policy/policy_drone_allow.rego` and `policy_change_management/policy/policy_drone_decline.rego`

### Some Basic Tests/Checks for the Deployments
- If you look carefully from `src/sagely/k8s_deployment/istio-opa/opa_config.yml`, after the deployment, only username from header called `alice` or `bob` or `charlie` can have some basic permisison. Therefore, most requests coming to the `minikube` are rejected.
    ```bash
    # Define user-role mapping
    user_roles = {
      "alice": ["guest"],
      "bob": ["admin"],
      "charlie": ["user"],
    }
    ```
- To enable the permission with current service, especially the current application, called `object_classification_v2`, we need to execute the command from [Policy Management](#policy-management) for the cluster

- Visualize the Errors/Success via Jaeger UI
  ```bash
  http://<IP_cluster>/jaeger
  # Eg. http://192.168.49.2/jaeger
  ```

### Troubleshooting

- **500 error codes:** These errors are usually related to missing timestamps in the request headers. Carefully check the headers of your requests.
- **403 error codes:** These errors are related to authorization. Check if the ID fits with the rego policies.

## References

- [SAGELY - Context-aware Holistic Service Policy Enforcement across Swarm-Edge Continuum](https://research.aalto.fi/files/183265011/Dynamic_policy_ICWS_10-3.pdf), IEEE ICWS 2025, [Slides](doc/20250711-ICWS-hong3nguyen-presentation.pdf)


If you use SAGELY in your research, please cite our paper:

```bibtex
@INPROCEEDINGS{nguyen_2025_sagely,
  author={Nguyen, Hong-Tri and Yuan, Liang and Nguyen, Anh-Dung and Babar, M. Ali and Truong, Hong-Linh},
  booktitle={2025 IEEE International Conference on Web Services (ICWS)}, 
  title={SAGELY - Context-Aware Holistic Service Policy Enforcement Across Swarm-Edge Continuum}, 
  year={2025},
  pages={607-617},
  doi={10.1109/ICWS67624.2025.00083}}
```
