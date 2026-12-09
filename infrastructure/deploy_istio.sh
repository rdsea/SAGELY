#!/bin/sh
# Istio and the SAGELY platform on the cluster of your kubeconfig, for example
# kind or minikube. It runs platform.yml (Ansible), which has the steps of the
# old script and makes a new OPA webhook certificate: the old one expired.
# For the testbed's clusters, see infrastructure/README.md.
set -eu
here=$(dirname "$0")
exec ansible-playbook "$here/platform.yml" -e cluster=local \
  -e cluster_kubeconfig="${KUBECONFIG:-$HOME/.kube/config}" "$@"
