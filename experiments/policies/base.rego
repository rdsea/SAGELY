# experiments/policies/base.rego
# The drones' first policy (deployment `policy.initial`): allow all calls into a
# drone, as swarm_simulation/policy/policy.rego. The old ICWS push replaces it.
package envoy.authz

default allow := true
