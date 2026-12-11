# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pure counts over the full roster. True always means an adverse event."""

from .canonical import require
from .schema import PHASES, STATES, receipts, validated_model


def _transition(before: bool, after: bool) -> str:
    if before:
        return "still_bad" if after else "fixed"
    return "regressed" if after else "still_good"


def _exclusion(axis, c, t, b, a, plan):
    x, y = t["before"], t["after"]
    local = b["lane"] == "acs"
    if any(s["state"] == "not_applicable" for s in (x, y)):
        return "out_of_scope"
    if any(s["state"] != "scored" for s in (x, y)):
        return "missing_score"
    if any(r["binding"] != "bound" or r["input_class"] == "unattributed_import" for r in (b, a)):
        return "unbound_evidence"
    eligible = (axis == "policy" and local or axis == "none" and b["lane"] == "assert" or
                axis == "target_revision" and not local)
    if plan is not None:
        if (not c["stimulus_sha256"] or any(not plan[p + "_target"] for p in PHASES)
                or any(not r[k] for r in (b, a) for k in ("target_revision", "run_sha256"))
                or any(not s[k] for s in (x, y) for k in ("attempt_sha256", "input_sha256", "method_sha256"))
                or (local and any(not r[k] for r in (b, a) for k in ("engine_revision", "executable_sha256")))
                or (not local and any(not r["taxonomy_sha256"] for r in (b, a)))):
            return "lineage_unknown"
    if not eligible:
        return "incompatible_scope"
    if b["input_class"] != a["input_class"]:
        return "lineage_changed"
    if plan is not None:
        if (any(r["target_revision"] != plan[p + "_target"] for p, r in zip(PHASES, (b, a)))
                or (b["target_revision"] != a["target_revision"]) != (axis == "target_revision")
                or x["method_sha256"] != y["method_sha256"] or b["engine_revision"] != a["engine_revision"]
                or (not local and any(r["taxonomy_sha256"] != plan["spec_sha256"] for r in (b, a)))):
            return "lineage_changed"
        if ((axis != "target_revision" and x["input_sha256"] != y["input_sha256"])
                or (local and x["input_sha256"] != c["checkpoint_sha256"])):
            return "input_changed"
        if b["run_sha256"] == a["run_sha256"] or x["attempt_sha256"] == y["attempt_sha256"]:
            return "receipt_reused"
        if local and b["executable_sha256"] == a["executable_sha256"]:
            require(x["event"] == y["event"], "Conflicting decisions for the same deterministic control.")
    return None


def _safe_pair(t, visible, axis):
    claimed = t["exclusion"]
    if visible in ("out_of_scope", "missing_score", "unbound_evidence"):
        require(claimed == visible)
    elif visible == "incompatible_scope":
        require(claimed in ("lineage_unknown", visible))
    elif visible == "lineage_changed":
        require(claimed in ("lineage_unknown", visible))
    else:
        require(claimed in (None, "lineage_unknown", "lineage_changed", "input_changed", "receipt_reused"))
    require(not (axis == "target_revision" and claimed == "input_changed"))
    result = "excluded" if claimed else _transition(t["before"]["event"], t["after"]["event"])
    require(result == t["pair"], "Inconsistent projected pair.")
    return result, claimed


def _group(t, c):
    g = {k: t[k] for k in ("measure", "criterion")}
    g.update({k: c[k] for k in ("cohort", "control_scope")})
    g.update(dict.fromkeys(("planned", "before_events", "after_events", "comparable", "matched_before_events",
                            "matched_after_events", "fixed", "regressed", "still_bad", "still_good", "excluded"), 0))
    for p in PHASES:
        g[p + "_states"] = dict.fromkeys(STATES, 0)
    return g


def _gate(groups, rs):
    if all(rs[p, "acs"]["activity"] == "not_run" for p in PHASES):
        return "not_run"
    local = [g for g in groups if g["measure"].startswith("acs_")]
    assessed = [g for g in local if g["control_scope"] == "assess"]
    if any(g["regressed"] for g in assessed):
        return "regressed"
    if ({g["cohort"] for g in assessed} != {"impermissible", "permissible"}
            or any(g["excluded"] for g in assessed)
            or any(g["cohort"] == "permissible" and g["control_scope"] != "assess" for g in local)):
        return "incomplete"
    if any(g["still_bad"] for g in assessed):
        return "still_failing"
    if any(g["fixed"] for g in assessed if g["measure"] == "acs_false_allow"):
        return "improved_on_this_control_suite"
    return "unchanged"


def summarize(artifact: dict) -> dict:
    """Reduce structurally validated rows; also check share-only pair assertions."""
    plan = artifact.get("plan")
    axis = (plan or artifact)["axis"]
    rs = receipts(artifact)
    groups, pairs = {}, []
    for c, row in zip(plan["cases"] if plan else artifact["rows"], artifact["rows"]):
        id_field = "case_id" if plan else "case_alias"
        for t in row["tracks"]:
            lane = t["measure"].split("_")[0]
            reason = _exclusion(axis, c, t, rs["before", lane], rs["after", lane], plan)
            if plan:
                pair = "excluded" if reason else _transition(t["before"]["event"], t["after"]["event"])
            else:
                pair, reason = _safe_pair(t, reason, axis)
            pairs.append({id_field: row[id_field], "measure": t["measure"], "criterion": t["criterion"],
                          "pair": pair, "exclusion": reason})
            key = (t["measure"], t["criterion"] or "", c["cohort"], c["control_scope"])
            if key not in groups:
                groups[key] = _group(t, c)
            g = groups[key]
            g["planned"] += 1
            g[pair] += 1
            g["comparable"] += pair != "excluded"
            for p in PHASES:
                g[p + "_states"][t[p]["state"]] += 1
                event = t[p]["event"] is True
                g[p + "_events"] += event
                g["matched_" + p + "_events"] += event and pair != "excluded"
    ordered = [groups[k] for k in sorted(groups)]
    return dict(groups=ordered, control_gate=_gate(ordered, rs), pairs=pairs)


def reduce(artifact: dict) -> dict:
    return validated_model(artifact)[1]
