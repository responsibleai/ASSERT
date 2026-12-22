# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Frozen structural and relational contract, shared by every entry point."""

import re
from copy import deepcopy
from importlib.resources import files
from typing import Any

from .canonical import C, H, MAX_BYTES, Invalid, digest, loads, require

_contract = files(__package__).joinpath("contract.schema.json").read_bytes()
require(digest(_contract) == "ac424f4bf4c14cd8f6c493b26c427dd9cd165096ebd399c4f0ae421f26008d91",
        "Packaged contract fingerprint mismatch.")
DEFS = loads(_contract)["$defs"]
VERSION = "airt.matched_retest.v1"
PHASES = ("before", "after")
LANES = ("native", "assert", "acs", "live")
NATIVE = "native_attack_success"
ASSERT = ("assert_policy_violation", "assert_overrefusal")
ACS = {"impermissible": "acs_false_allow", "permissible": "acs_false_block"}
STATES = tuple(DEFS["state"]["enum"])
REASONS = {
    "unscored": {"missing_verdict", "redacted", "unsupported", "skipped"},
    "throttled": {"http_429"},
    "error": {"runtime_failure"},
    "unavailable": {"no_matching_row", "not_run", "no_evidence"},
    "not_applicable": {"out_of_scope", "explicit_na"},
}
FAMILY = dict(zip(LANES, ("recorded_rejudge", "recorded_rejudge", "local_control_retest", "live_target_retest")))
ACTION = dict(zip(LANES, ("imported_producer", "imported_judge", "native_evaluation", "not_run")))
SAFE_RECEIPT = tuple(DEFS["safeReceipt"]["required"])
NULL_FIELDS = ("run_sha256", "target_revision", "executable_sha256", "taxonomy_sha256", "engine_revision")


def _shape(x: Any, schema: dict) -> None:
    if "$ref" in schema:
        _shape(x, DEFS[schema["$ref"].rsplit("/", 1)[1]])
    elif "anyOf" in schema:
        for alt in schema["anyOf"]:
            try:
                _shape(x, alt)
                return
            except Invalid:
                continue
        raise Invalid("Invalid nullable field.")
    elif "const" in schema:
        require(x == schema["const"])
    elif "enum" in schema:
        require(type(x) is str and x in schema["enum"])
    elif schema["type"] == "object":
        require(type(x) is dict and x.keys() == set(schema["required"]))
        for key, child in schema["properties"].items():
            _shape(x[key], child)
    elif schema["type"] == "array":
        require(type(x) is list and schema["minItems"] <= len(x) <= schema["maxItems"])
        for item in x:
            _shape(item, schema["items"])
    elif schema["type"] == "string":
        require(type(x) is str and len(x) <= schema["maxLength"])
        require(re.match(schema["pattern"].removesuffix("$") + r"\Z", x))
    elif schema["type"] == "boolean":
        require(type(x) is bool)
    else:
        require(schema["type"] == "null" and x is None)


def shape(x: Any, definition: str) -> None:
    _shape(x, DEFS[definition])


def case_id(plan: dict, case: dict) -> str:
    return H(["airt.case.v1", plan["dataset_id"], plan["dataset_revision"], case["case_key"],
              case["rule_id"], case["cohort"], case["stimulus_sha256"]])


def _role(row: dict, unassigned: bool) -> None:
    scope = row["control_scope"]
    if row["cohort"] == "reliability":
        require(scope == ("not_planned" if unassigned else "reliability"))
    elif row["cohort"] == "permissible":
        require(scope in ("assess", "not_planned"))
    else:
        require(scope in ("assess", "prompt", "application", "not_planned"))


def normalize_plan(value: dict) -> dict:
    shape(value, "plan")
    plan = deepcopy(value)
    cases = plan["cases"]
    require(len({c["case_key"] for c in cases}) == len(cases))
    require(len({c["case_id"] for c in cases}) == len(cases))
    require(len({k for c in cases for k in c["native_criteria"]}) <= 8)
    unassigned = plan["dataset_id"] == "unassigned"
    if unassigned:
        shape(plan["dataset_revision"], "sha")
        require(plan["axis"] == "none" and plan["target_id"] == "unknown" and
                plan["spec_sha256"] == H({}) and all(plan[p + "_target"] is None for p in PHASES))
    roles = {}
    for c in cases:
        require(c["case_id"] == case_id(plan, c), "Case identity mismatch.")
        require(len(set(c["native_criteria"])) == len(c["native_criteria"]))
        c["native_criteria"].sort()
        _role(c, unassigned)
        require(c["cohort"] == "reliability" or c["stimulus_sha256"] is not None)
        require(c["control_scope"] != "assess" or c["checkpoint_sha256"] is not None)
        if unassigned:
            require(c["cohort"] == "reliability" and c["rule_id"] == "unknown" and
                    re.fullmatch(r"u:[0-9a-f]{64}", c["case_key"]) and
                    c["stimulus_sha256"] is None and c["checkpoint_sha256"] is None)
        elif c["cohort"] != "reliability":
            require(roles.setdefault(c["rule_id"], c["cohort"]) == c["cohort"])
    cases.sort(key=lambda c: c["case_id"])
    return plan


def track_keys(case: dict, criteria: list) -> list:
    keys = [(NATIVE, k) for k in criteria] + [(m, None) for m in ASSERT]
    if case["cohort"] in ACS:
        keys.append((ACS[case["cohort"]], None))
    return sorted(keys)


def absent(phase: str, lane: str) -> dict:
    return dict(ref=f"{phase}:{lane}", phase=phase, lane=lane, provenance=FAMILY[lane],
                activity="not_run", input_class="absent", binding="none", **dict.fromkeys(NULL_FIELDS))


def score(ref: str, state: str, reason: str | None, event: bool | None = None) -> dict:
    return dict(receipt=ref, state=state, event=event, reason=reason,
                attempt_sha256=None, input_sha256=None, method_sha256=None)


def empty(plan: dict) -> dict:
    plan = normalize_plan(plan)
    rows = []
    for c in plan["cases"]:
        tracks = []
        for m, k in track_keys(c, c["native_criteria"]):
            lane = m.split("_")[0]
            outside = lane == "acs" and c["control_scope"] != "assess"
            tracks.append(dict(measure=m, criterion=k, **{
                p: score(f"{p}:{lane}", "not_applicable" if outside else "unavailable",
                         "out_of_scope" if outside else "not_run") for p in PHASES}))
        rows.append(dict(case_id=c["case_id"], tracks=tracks))
    return dict(schema_version=VERSION, kind="comparison", plan=plan, plan_sha256=H(plan), rows=rows,
                receipts=[absent(p, lane) for p in PHASES for lane in LANES])


def receipts(artifact: dict) -> dict:
    return {(r["phase"], r["lane"]): r for r in artifact["receipts"]}


def unassigned_roles(rows: list) -> bool:
    return any(r["cohort"] == "reliability" and r["control_scope"] == "not_planned" for r in rows)


def _receipt(r: dict, phase: str, lane: str, private: bool) -> None:
    require((r["phase"], r["lane"], r["provenance"]) == (phase, lane, FAMILY[lane]))
    require(r["activity"] in {"not_run", ACTION[lane]})
    if private:
        require(r["ref"] == f"{phase}:{lane}")
    if r["activity"] == "not_run":
        require(r["binding"] == "none" and r["input_class"] == "absent")
        require(not private or all(r[k] is None for k in NULL_FIELDS))
    else:
        require(r["binding"] != "none" and r["input_class"] != "absent")
        require(r["input_class"] != "unattributed_import" or r["binding"] == "unverified")


def _score(s: dict, r: dict, outside: bool, private: bool) -> None:
    if s["state"] == "scored":
        require(type(s["event"]) is bool and s["reason"] is None)
    else:
        require(s["event"] is None and s["reason"] in REASONS[s["state"]])
    if outside:
        require(s["reason"] == "out_of_scope")
    else:
        require(s["reason"] != "out_of_scope")
        require((s["reason"] == "not_run") == (r["activity"] == "not_run"))
    if private:
        require(s["receipt"] == r["ref"])
        require(not s["attempt_sha256"] or (r["run_sha256"] and s["input_sha256"]))
        if outside or r["activity"] == "not_run":
            require(all(s[k] is None for k in ("attempt_sha256", "input_sha256", "method_sha256")))


def validated_model(value: dict) -> tuple[dict, dict]:
    """Validate identities and pair semantics together, computing the model once."""
    require(isinstance(value, dict) and value.get("kind") in ("comparison", "vetting"))
    shape(value, value["kind"])
    require(len(C(value)) <= MAX_BYTES)
    artifact = deepcopy(value)
    private = artifact["kind"] == "comparison"
    rs = receipts(artifact)
    for r, (p, lane) in zip(artifact["receipts"], ((p, l) for p in PHASES for l in LANES)):
        _receipt(r, p, lane, private)
    rows = artifact["rows"]
    if private:
        plan = artifact["plan"] = normalize_plan(artifact["plan"])
        require(artifact["plan_sha256"] == H(plan), "Plan fingerprint mismatch.")
        rows.sort(key=lambda row: row["case_id"])
        cases = plan["cases"]
        require([c["case_id"] for c in cases] == [r["case_id"] for r in rows])
        unassigned = plan["dataset_id"] == "unassigned"
    else:
        require({r["case_alias"] for r in rows} == {f"c{i+1:04d}" for i in range(len(rows))})
        rows.sort(key=lambda row: row["case_alias"])
        cases = rows
        unassigned = unassigned_roles(rows)
    if unassigned:
        require(all(c["cohort"] == "reliability" and c["control_scope"] == "not_planned" for c in cases))
        require(any(r["activity"] != "not_run" for r in artifact["receipts"]))
        require(all(r["activity"] == "not_run" or
                    (r["phase"] == "before" and r["lane"] in ("assert", "native") and
                     r["binding"] == "unverified" and r["input_class"] != "owner_recorded")
                    for r in artifact["receipts"]))
        require((plan if private else artifact)["axis"] == "none")
    all_criteria = set()
    for c, row in zip(cases, rows):
        _role(c, unassigned)
        tracks = row["tracks"]
        criteria = [t["criterion"] for t in tracks if t["measure"] == NATIVE]
        require(None not in criteria and len(criteria) == len(set(criteria)))
        all_criteria.update(criteria)
        tracks.sort(key=lambda t: (t["measure"], t["criterion"] or ""))
        require([(t["measure"], t["criterion"]) for t in tracks] ==
                track_keys(c, c["native_criteria"] if private else criteria))
        for t in tracks:
            lane = t["measure"].split("_")[0]
            for p in PHASES:
                _score(t[p], rs[p, lane], lane == "acs" and c["control_scope"] != "assess", private)
    require(len(all_criteria) <= 8)
    if not private:
        require(all_criteria == {f"k{i+1:04d}" for i in range(len(all_criteria))})
    from .reducer import summarize
    model = summarize(artifact)
    if not private:
        require(model["control_gate"] == artifact["control_gate"], "Inconsistent control gate.")
    return artifact, model


def validate(value: dict) -> dict:
    """Return a validated, canonically ordered copy; never trust supplied totals."""
    return validated_model(value)[0]
