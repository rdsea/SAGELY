# The gcs's drone door (step W5; doc/20261201-design-services.md, section 6).
#
# The uplink's Envoy asks this policy about every call to 10.43.255.1:1342
# (opa: plugins.envoy_ext_authz_grpc.path=gcs/door/allow). A drone may call the
# registry's paths in its own name only. Its client names it in a header,
# "Authorization: Basic <drone>:<group>" (member.py: Door), and the gcs takes
# the name from there. So this policy checks that name:
# - With SPIRE (step J3; doc/20261203-design-join-and-missions.md, 4.3): the
#   uplink takes only calls with a certificate from SPIRE (mTLS), and Envoy
#   gives its URI SAN, the SPIFFE ID, as source.principal. The header's name
#   must be the SPIFFE ID's: spiffe://sagely/uav/<drone>. The call comes from
#   the drone's Envoy, so its address is not checked.
# - Without SPIRE: the name must be the drone whose swarm_net address made the
#   call. Nothing proves the name then.
# Which one applies, the connection decides: with SPIRE, the uplink's door has
# no way in without a certificate; without it, no call has one.
#
# data.drones is ground/drones.json: [{"name", "sysid", "group", "address"}].
# Since step J1, the gcs changes it at runtime, as spares join and leave
# (gcs/opa.py), and the uplink's ways to the clusters ask too. Since step J4,
# a drone that asked to join has a "stage": accepted, then active once the gcs
# sees it work. A drone without one is active.
package gcs.door

default allow := false

allow if {
	some drone in data.drones
	drone.name == caller
	call_allowed
}

# The uplink's ways to the clusters (step J1). Envoy's network ext_authz asks
# once per TCP connection, with no HTTP part: only the drones in data.drones
# get through, and since J4 only the active ones.
allow if {
	not input.attributes.request.http
	some drone in data.drones
	drone.address == source
	object.get(drone, "stage", "active") == "active"
}

# And the ground itself: the gcs checks each cluster through the uplink, as a
# drone's upload goes (gcs/discovery.py). A connection to the ground's own
# address comes from that address.
allow if {
	not input.attributes.request.http
	source == input.attributes.destination.address.socketAddress.address
}

source := input.attributes.source.address.socketAddress.address

# The caller's SPIFFE ID, from its certificate; "" for a call without one.
principal := object.get(input.attributes.source, "principal", "")

uav := "spiffe://sagely/uav/"

# The name in "Basic <drone>:<group>".
said := name if {
	[kind, credentials] := split(input.attributes.request.http.headers.authorization, " ")
	kind == "Basic"
	[name, _] := split(credentials, ":")
}

# With SPIRE (J3): the SVID names the drone, and the header says the same.
caller := said if {
	startswith(principal, uav)
	said == substring(principal, count(uav), -1)
}

# Without SPIRE: the drone with the call's source address.
caller := said if {
	principal == ""
	some drone in data.drones
	drone.name == said
	drone.address == source
}

method := input.attributes.request.http.method

# The path without its query, in parts: /get-command/a/b is ["get-command", "a", "b"].
path := input.parsed_path

call_allowed if {
	method == "POST"
	path in [["notify-leader"], ["heartbeat"], ["update-counter"]]
}

call_allowed if {
	method == "GET"
	path in [["get-counter"], ["get-leader"], ["services"]]
}

# A drone reads and deletes its own commands only.
call_allowed if {
	method in {"GET", "DELETE"}
	count(path) == 3
	path[0] == "get-command"
	path[1] == caller
}

# Step J2: a spare asks to join etcd, and reads the answer. The gcs answers
# only the spares of client groups.
call_allowed if {
	method in {"GET", "POST"}
	path == ["etcd", "join"]
}

# A member's client posts what it did with its own etcd command.
call_allowed if {
	method == "POST"
	path == ["command-result", caller]
}

# Step J4: a spare asks to join (POST /register), and reads the answer (GET
# /register), before the gcs has it in data.drones. With SPIRE only: its SVID
# names it, and the header says the same. The gcs then asks onboard.rego.
allow if {
	method in {"GET", "POST"}
	path == ["register"]
	startswith(principal, uav)
	caller
}
