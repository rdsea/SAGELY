# Tests of door.rego: opa test swarm_simulation/src/ground_control_station/policy
package gcs.door_test

import data.gcs.door

drones := [
	{"name": "drone_101", "sysid": 101, "group": "survey", "address": "10.43.1.101"},
	{"name": "drone_102", "sysid": 102, "group": "survey", "address": "10.43.1.102"},
]

# A call as Envoy's ext_authz sends it, with the path parts that opa adds.
call(method, path, source, authorization) := {
	"attributes": {
		"source": {"address": {"socketAddress": {"address": source, "portValue": 41000}}},
		"request": {"http": {
			"method": method,
			"path": path,
			"headers": {"authorization": authorization},
		}},
	},
	"parsed_path": split(trim_prefix(split(path, "?")[0], "/"), "/"),
}

allowed(method, path, source, authorization) if {
	door.allow with input as call(method, path, source, authorization)
		with data.drones as drones
}

test_a_drone_calls_in_its_own_name if {
	allowed("POST", "/notify-leader", "10.43.1.101", "Basic drone_101:survey")
	allowed("POST", "/heartbeat", "10.43.1.101", "Basic drone_101:survey")
	allowed("POST", "/update-counter", "10.43.1.101", "Basic drone_101:survey")
	allowed("GET", "/get-counter?group_id=survey", "10.43.1.101", "Basic drone_101:survey")
	allowed("GET", "/get-leader?group_id=survey", "10.43.1.101", "Basic drone_101:survey")
	allowed("GET", "/services", "10.43.1.102", "Basic drone_102:survey")
	allowed("GET", "/get-command/drone_101/change-group-or-id", "10.43.1.101", "Basic drone_101:survey")
	allowed("DELETE", "/get-command/drone_101/change-task-parameter", "10.43.1.101", "Basic drone_101:x")
}

test_another_drones_name_is_refused if {
	not allowed("POST", "/heartbeat", "10.43.1.101", "Basic drone_102:survey")
	not allowed("GET", "/get-counter?group_id=survey", "10.43.1.102", "Basic drone_101:survey")
}

test_an_unknown_caller_is_refused if {
	not allowed("POST", "/heartbeat", "10.43.9.9", "Basic drone_101:survey")
	not allowed("POST", "/heartbeat", "10.43.1.101", "Basic drone_999:survey")
	not allowed("POST", "/heartbeat", "10.43.1.101", "")
	not allowed("POST", "/heartbeat", "10.43.1.101", "Bearer drone_101:survey")
	not allowed("POST", "/heartbeat", "10.43.1.101", "Basic drone_101")
}

test_only_the_registry_paths if {
	not allowed("GET", "/drones", "10.43.1.101", "Basic drone_101:survey")
	not allowed("POST", "/send-command/change-group-or-id", "10.43.1.101", "Basic drone_101:survey")
	not allowed("POST", "/get-counter", "10.43.1.101", "Basic drone_101:survey")
	not allowed("GET", "/heartbeat", "10.43.1.101", "Basic drone_101:survey")
	not allowed("GET", "/notify-leader/x", "10.43.1.101", "Basic drone_101:survey")
}

# A TCP connection to the uplink's way to a cluster, as Envoy's network
# ext_authz sends it: no request part (step J1).
connection(source) := {
	"attributes": {
		"source": {"address": {"socketAddress": {"address": source, "portValue": 41000}}},
		"destination": {"address": {"socketAddress": {"address": "10.43.255.1", "portValue": 9080}}},
	},
	"parsed_path": [""],
}

connects(source) if {
	door.allow with input as connection(source) with data.drones as drones
}

test_a_listed_drone_reaches_the_clusters if {
	connects("10.43.1.101")
	connects("10.43.1.102")
}

test_others_do_not_reach_the_clusters if {
	not connects("10.43.1.103") # a spare that has not joined
	not connects("10.43.9.9")
}

test_the_ground_itself_reaches_the_clusters if {
	connects("10.43.255.1")
}

test_a_spare_that_joins_reaches_them if {
	spare := {"name": "drone_103", "sysid": 103, "group": "survey", "address": "10.43.1.103"}
	door.allow with input as connection("10.43.1.103")
		with data.drones as array.concat(drones, [spare])
}

test_an_http_call_needs_its_name_still if {
	# The rules for TCP do not open the door: a call without its name fails.
	not allowed("POST", "/heartbeat", "10.43.1.101", "")
	not allowed("POST", "/heartbeat", "10.43.255.1", "")
}

test_only_its_own_commands if {
	not allowed("GET", "/get-command/drone_102/change-group-or-id", "10.43.1.101", "Basic drone_101:survey")
	not allowed("DELETE", "/get-command/drone_102/change-group-or-id", "10.43.1.101", "Basic drone_101:survey")
	not allowed("POST", "/get-command/drone_101/change-group-or-id", "10.43.1.101", "Basic drone_101:survey")
	not allowed("GET", "/get-command/drone_101", "10.43.1.101", "Basic drone_101:survey")
}

# Step J2: etcd's joins.
test_a_drone_asks_to_join_etcd if {
	allowed("POST", "/etcd/join", "10.43.1.102", "Basic drone_102:survey")
	allowed("GET", "/etcd/join", "10.43.1.102", "Basic drone_102:survey")
	allowed("GET", "/get-command/drone_101/etcd", "10.43.1.101", "Basic drone_101:survey")
	allowed("POST", "/command-result/drone_101", "10.43.1.101", "Basic drone_101:survey")
}

test_etcd_calls_need_a_listed_drone_in_its_own_name if {
	not allowed("POST", "/etcd/join", "10.43.1.103", "Basic drone_103:survey") # not admitted
	not allowed("POST", "/etcd/join", "10.43.1.101", "Basic drone_102:survey")
	not allowed("POST", "/command-result/drone_102", "10.43.1.101", "Basic drone_101:survey")
	not allowed("POST", "/command-result/drone_101", "10.43.1.102", "Basic drone_101:survey")
	not allowed("DELETE", "/etcd/join", "10.43.1.101", "Basic drone_101:survey")
	not allowed("GET", "/command-result/drone_101", "10.43.1.101", "Basic drone_101:survey")
	not allowed("POST", "/command-result/drone_101/x", "10.43.1.101", "Basic drone_101:survey")
}

# Step J3: with SPIRE, the uplink checks the caller's certificate, and Envoy
# gives its SPIFFE ID. The call comes from the drone's Envoy (10.43.0.n).
signed(method, path, principal, authorization) := object.union(
	call(method, path, "10.43.0.101", authorization),
	{"attributes": {"source": {"principal": principal}}},
)

allowed_signed(method, path, principal, authorization) if {
	door.allow with input as signed(method, path, principal, authorization)
		with data.drones as drones
}

test_spire_a_drone_calls_with_its_svid if {
	allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_101", "Basic drone_101:survey")
	allowed_signed("GET", "/get-command/drone_101/etcd", "spiffe://sagely/uav/drone_101", "Basic drone_101:survey")
	allowed_signed("POST", "/command-result/drone_102", "spiffe://sagely/uav/drone_102", "Basic drone_102:survey")
	allowed_signed("POST", "/etcd/join", "spiffe://sagely/uav/drone_102", "Basic drone_102:survey")
}

test_spire_the_header_must_name_the_svids_drone if {
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_102", "Basic drone_101:survey")
	not allowed_signed("GET", "/get-command/drone_101/etcd", "spiffe://sagely/uav/drone_102", "Basic drone_101:survey")
	not allowed_signed("POST", "/command-result/drone_101", "spiffe://sagely/uav/drone_102", "Basic drone_102:survey")
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_101", "")
}

test_spire_only_listed_drones_and_their_ids if {
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_103", "Basic drone_103:survey") # not admitted
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/ground/uplink", "Basic drone_101:survey")
	not allowed_signed("POST", "/heartbeat", "spiffe://other/uav/drone_101", "Basic drone_101:survey")
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/node/drone_101", "Basic drone_101:survey")
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_101/x", "Basic drone_101/x:survey")
	not allowed_signed("GET", "/drones", "spiffe://sagely/uav/drone_101", "Basic drone_101:survey")
}

test_spire_a_certificate_turns_the_address_check_off if {
	# A call with a certificate never falls back to the address: drone_102's
	# SVID from drone_101's own address, naming drone_101, is refused.
	request := object.union(
		call("POST", "/heartbeat", "10.43.1.101", "Basic drone_101:survey"),
		{"attributes": {"source": {"principal": "spiffe://sagely/uav/drone_102"}}},
	)
	not door.allow with input as request with data.drones as drones
}

test_no_source_refuses if {
	request := json.remove(call("POST", "/heartbeat", "10.43.1.101", "Basic drone_101:survey"), ["attributes/source"])
	not door.allow with input as request with data.drones as drones
}

# Step J4: a drone asks to join.
test_spire_a_spare_asks_to_join if {
	# drone_105 is not in data.drones yet.
	allowed_signed("POST", "/register", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
	allowed_signed("GET", "/register", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
	allowed_signed("POST", "/register", "spiffe://sagely/uav/drone_101", "Basic drone_101:survey")
}

test_spire_a_spare_asks_in_its_own_name_only if {
	not allowed_signed("POST", "/register", "spiffe://sagely/uav/drone_106", "Basic drone_105:survey")
	not allowed_signed("POST", "/register", "spiffe://sagely/node/drone_105", "Basic drone_105:survey")
	not allowed_signed("POST", "/register", "spiffe://sagely/uav/drone_105", "")
	not allowed_signed("DELETE", "/register", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
	not allowed_signed("GET", "/register/drone_105", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")

	# A spare that asked is not in data.drones: the other paths stay closed.
	not allowed_signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
	not allowed_signed("POST", "/etcd/join", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
}

test_without_spire_no_drone_asks if {
	not allowed("POST", "/register", "10.43.1.101", "Basic drone_101:survey")
	not allowed("GET", "/register", "10.43.1.101", "Basic drone_101:survey")
}

accepted := {"name": "drone_105", "sysid": 105, "group": "survey", "address": "10.43.1.105", "stage": "accepted"}

active := object.union(accepted, {"stage": "active"})

test_an_accepted_drone_calls_the_door if {
	door.allow with input as signed("POST", "/heartbeat", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
		with data.drones as array.concat(drones, [accepted])
	door.allow with input as signed("POST", "/etcd/join", "spiffe://sagely/uav/drone_105", "Basic drone_105:survey")
		with data.drones as array.concat(drones, [accepted])
}

test_only_an_active_drone_reaches_the_clusters if {
	not door.allow with input as connection("10.43.1.105") with data.drones as array.concat(drones, [accepted])
	door.allow with input as connection("10.43.1.105") with data.drones as array.concat(drones, [active])

	# drones.json has no stages: its drones are active.
	connects("10.43.1.101")
}
