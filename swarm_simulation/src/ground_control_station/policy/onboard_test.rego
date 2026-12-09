# Tests of onboard.rego: opa test swarm_simulation/src/ground_control_station/policy
package gcs.onboard_test

import data.gcs.onboard

settings := {
	"addresses": ["10.43.0.105", "10.43.0.106"],
	"macs": ["02:42:0a:2b:00:69", "02:42:0a:2b:00:6a"],
	"name_pattern": "^drone_[0-9]{3}$",
	"groups": {
		"survey": {"max_drones": 6, "models": ["x500"], "accept": "operator"},
		"inspect": {"max_drones": 3, "models": ["x500"], "accept": "policy"},
	},
}

# drone_105 asks to join survey, as the gcs puts it to opa.
good := {
	"principal": "spiffe://sagely/uav/drone_105",
	"source": "10.43.0.105",
	"mac": "02:42:0a:2b:00:69",
	"request": {"name": "drone_105", "sysid": 105, "group": "survey", "model": "x500"},
	"slot": {"sysid": 105, "group": "survey", "model": "x500"},
	"state": {"drones": ["drone_101", "drone_102"], "members": 2, "approved": false},
	"settings": settings,
}

decide(request) := d if {
	d := onboard.decision with input as request
}

# object.union merges nested objects: it changes keys, it does not remove
# them. json.remove does.
changed(change) := object.union(good, change)

refused(request, reasons) if {
	decide(request) == {"result": "refuse", "reasons": reasons}
}

test_all_pass_so_you_decide if {
	decide(good) == {"result": "ask", "reasons": {"you accept this group's drones"}}
}

test_a_group_that_says_policy_accepts if {
	request := changed({
		"request": {"group": "inspect"},
		"slot": {"group": "inspect"},
	})
	decide(request) == {"result": "accept", "reasons": set()}
}

test_a_drone_that_you_approved_is_accepted if {
	decide(changed({"state": {"approved": true}})) == {"result": "accept", "reasons": set()}
}

test_a_group_without_accept_asks_you if {
	request := json.remove(good, ["settings/groups/survey/accept"])
	decide(request).result == "ask"
}

test_an_address_not_in_the_list if {
	refused(changed({"source": "10.43.0.200"}), {"address 10.43.0.200 is not in the GCS's list"})
}

# A MAC that is not in the list, e.g. a container on Docker's default bridge.
test_an_unknown_mac if {
	refused(changed({"mac": "02:42:ac:11:00:02"}), {"MAC 02:42:ac:11:00:02 is not known"})
}

test_no_mac_for_the_address if {
	refused(changed({"mac": ""}), {"the ground sees no MAC for 10.43.0.105"})
}

test_a_name_off_the_pattern if {
	request := changed({
		"principal": "spiffe://sagely/uav/uav-5",
		"request": {"name": "uav-5"},
	})
	refused(request, {"name uav-5 does not match ^drone_[0-9]{3}$"})
}

test_the_default_pattern if {
	request := json.remove(
		changed({
			"principal": "spiffe://sagely/uav/drone_1050",
			"request": {"name": "drone_1050"},
		}),
		["settings/name_pattern"],
	)
	refused(request, {"name drone_1050 does not match ^drone_[0-9]{3}$"})
}

test_a_name_that_is_there_already if {
	refused(
		changed({"state": {"drones": ["drone_101", "drone_105"]}}),
		{"a drone named drone_105 is there already"},
	)
}

test_a_group_that_the_gcs_does_not_have if {
	refused(changed({"request": {"group": "relay"}}), {"the GCS has no group relay"})
}

test_a_full_group if {
	refused(changed({"state": {"members": 6}}), {"group survey is full: 6 of 6 drones"})
}

test_a_model_that_the_group_does_not_take if {
	request := changed({
		"request": {"model": "rc_cessna"},
		"slot": {"model": "rc_cessna"},
	})
	refused(request, {"group survey does not take rc_cessna"})
}

test_another_model_than_the_plans if {
	request := changed({
		"request": {"model": "x500_cam"},
		"settings": {"groups": {"survey": {"models": ["x500", "x500_cam"]}}},
	})
	refused(request, {"the plan gives drone_105 the model x500, not x500_cam"})
}

test_another_group_than_the_plans_asks_you if {
	request := changed({"request": {"group": "inspect"}})
	decide(request) == {"result": "ask", "reasons": {"it asks to join inspect, but the plan has it in survey"}}
}

test_you_approved_it_for_another_group if {
	request := changed({"request": {"group": "inspect"}, "state": {"approved": true}})
	decide(request) == {"result": "accept", "reasons": set()}
}

# A template string writes a missing value as <undefined>: still a refusal.
test_a_slot_without_a_model_or_group_refuses if {
	approved := changed({"state": {"approved": true}})
	decide(json.remove(approved, ["slot/model"])) == {"result": "refuse", "reasons": {"the plan gives drone_105 the model <undefined>, not x500"}}
	decide(json.remove(approved, ["slot/group"])) == {"result": "refuse", "reasons": {"the policy could not check the request"}}
}

test_a_group_without_models_takes_none if {
	request := json.remove(good, ["settings/groups/survey/models"])
	refused(request, {"group survey does not take x500"})
}

test_an_svid_of_another_drone if {
	refused(
		changed({"principal": "spiffe://sagely/uav/drone_106"}),
		{"the SVID is spiffe://sagely/uav/drone_106, not spiffe://sagely/uav/drone_105"},
	)
}

test_a_call_without_an_svid if {
	refused(changed({"principal": ""}), {"the call has no SVID"})
}

test_no_slot_in_the_plan if {
	refused(changed({"slot": null}), {"the plan has no slot drone_105"})
}

test_another_mavlink_id_than_the_plans if {
	refused(changed({"request": {"sysid": 106}}), {"the plan gives drone_105 the MAVLink ID 105, not 106"})
}

test_several_reasons_at_once if {
	request := changed({"source": "10.43.0.200", "mac": "02:42:00:00:00:01", "request": {"group": "relay"}})
	refused(request, {
		"address 10.43.0.200 is not in the GCS's list",
		"MAC 02:42:00:00:00:01 is not known",
		"the GCS has no group relay",
	})
}

# Missing or wrong values refuse: each is a hard reason.

test_a_missing_mac_refuses if {
	d := decide(json.remove(good, ["mac"]))
	d.result == "refuse"
	"the input has no text mac" in d.reasons
}

test_a_missing_name_refuses if {
	d := decide(json.remove(good, ["request/name"]))
	d.result == "refuse"
	"the input has no text request.name" in d.reasons
}

test_a_missing_group_refuses if {
	d := decide(json.remove(good, ["request/group"]))
	d.result == "refuse"
	"the input has no text request.group" in d.reasons
}

test_a_missing_count_refuses if {
	refused(json.remove(good, ["state/members"]), {"the input has no number state.members"})
}

test_a_missing_list_of_drones_refuses if {
	refused(json.remove(good, ["state/drones"]), {"the input has no list state.drones"})
}

test_a_missing_approval_refuses if {
	refused(json.remove(good, ["state/approved"]), {"the input has no true or false state.approved"})
}

test_a_sysid_as_text_refuses if {
	d := decide(changed({"request": {"sysid": "105"}}))
	d.result == "refuse"
	"the input has no number request.sysid" in d.reasons
}

test_a_name_as_a_number_refuses if {
	d := decide(changed({"request": {"name": 105}}))
	d.result == "refuse"
	"the input has no text request.name" in d.reasons
}

test_an_empty_input_refuses if {
	d := decide({})
	d.result == "refuse"
	count(d.reasons) >= 10
}

test_no_input_refuses if {
	onboard.decision.result == "refuse"
}

test_an_input_that_is_not_an_object_refuses if {
	decide("drone_105").result == "refuse"
	decide([good]).result == "refuse"
}

test_without_settings_all_refuse if {
	refused(json.remove(good, ["settings"]), {
		"address 10.43.0.105 is not in the GCS's list",
		"MAC 02:42:0a:2b:00:69 is not known",
		"the GCS has no group survey",
	})
}

test_settings_that_are_not_an_object_refuse if {
	d := decide(changed({"settings": "all"}))
	d.result == "refuse"
	"the GCS has no group survey" in d.reasons
}

test_a_list_of_addresses_as_text_refuses if {
	d := decide(object.union(good, {"settings": {"addresses": "10.43.0.105"}}))
	d.result == "refuse"
}

test_a_wrong_pattern_refuses if {
	d := decide(object.union(good, {"settings": {"name_pattern": "(("}}))
	d.result == "refuse"
}

test_a_group_without_max_drones_is_full if {
	request := json.remove(good, ["settings/groups/survey/max_drones"])
	refused(request, {"group survey is full: 2 of 0 drones"})
}

# ------------------------------------------------------------------ status

seen := {
	"seen": {"heartbeat": true, "position": true, "px4": "standby", "etcd": "voting", "client": true},
	"plan": {"etcd": true, "client": true},
}

status(change) := s if {
	s := onboard.status with input as object.union(seen, change)
}

test_a_drone_that_works_is_active if {
	status({}) == {"ready": true, "active": true, "waits": set()}
}

test_an_armed_drone_is_ready_too if {
	status({"seen": {"px4": "active"}}).active
}

test_px4_must_pass_its_preflight_checks if {
	s := status({"seen": {"px4": "uninit"}})
	not s.ready
	not s.active
	s.waits == {"PX4 is uninit, not standby: its preflight checks do not pass yet"}
}

test_ready_while_the_learner_waits if {
	s := status({"seen": {"etcd": "learner", "client": false}})
	s.ready
	not s.active
	s.waits == {"its etcd member is learner, not voting", "its client has not called the door"}
}

test_no_heartbeat_and_no_position if {
	s := status({"seen": {"heartbeat": false, "position": false}})
	not s.ready
	s.waits == {"no HEARTBEAT from its autopilot", "no position from PX4"}
}

test_a_drone_without_etcd_and_client if {
	s := status({"plan": {"etcd": false, "client": false}, "seen": {"etcd": "none", "client": false}})
	s.active
	s.waits == set()
}

test_missing_values_wait if {
	s := onboard.status with input as {}
	s == {"ready": false, "active": false, "waits": {
		"no HEARTBEAT from its autopilot",
		"no position from PX4",
		"PX4 is , not standby: its preflight checks do not pass yet",
		"its etcd member is , not voting",
		"its client has not called the door",
	}}
}

test_a_missing_plan_needs_etcd_and_the_client if {
	s := onboard.status with input as json.remove(seen, ["plan"])
	s.ready
	not s.active
}

test_a_heartbeat_as_text_does_not_count if {
	not status({"seen": {"heartbeat": "true"}}).ready
}
