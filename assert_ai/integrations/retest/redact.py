# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Build a shareable packet from a closed allowlist, never by deleting fields."""

from random import SystemRandom

from .reducer import summarize
from .schema import PHASES, SAFE_RECEIPT, unassigned_roles, validate, validated_model


def project(value: dict, *, shuffle=None) -> dict:
    artifact, model = validated_model(value)
    shuffle = SystemRandom().shuffle if shuffle is None else shuffle
    rows = list(artifact["rows"])
    shuffle(rows)
    names = sorted({t["criterion"] for row in rows for t in row["tracks"] if t["criterion"] is not None})
    shuffle(names)
    aliases = {k: f"k{i:04d}" for i, k in enumerate(names, 1)}
    plan = artifact.get("plan")
    id_key = "case_id" if plan else "case_alias"
    cases = {c[id_key]: c for c in (plan["cases"] if plan else rows)}
    pairs = {(p[id_key], p["measure"], p["criterion"]): p for p in model["pairs"]}
    safe = dict(kind="vetting", schema_version=artifact["schema_version"], axis=(plan or artifact)["axis"],
                control_gate=model["control_gate"], rows=[],
                receipts=[{k: r[k] for k in SAFE_RECEIPT} for r in artifact["receipts"]])
    for i, row in enumerate(rows, 1):
        case = cases[row[id_key]]
        tracks = []
        for t in row["tracks"]:
            p = pairs[row[id_key], t["measure"], t["criterion"]]
            tracks.append(dict(measure=t["measure"], criterion=aliases.get(t["criterion"]),
                               pair=p["pair"], exclusion=p["exclusion"],
                               **{phase: {k: t[phase][k] for k in ("state", "event", "reason")} for phase in PHASES}))
        safe["rows"].append(dict(case_alias=f"c{i:04d}", cohort=case["cohort"],
                                 control_scope=case["control_scope"], tracks=tracks))
    return validate(safe)


def blocked(model):
    return sum(g["after_events"] for g in model["groups"] if g["measure"] == "acs_false_block")


def markdown(value: dict) -> str:
    safe = project(value) if value.get("kind") == "comparison" else validate(value)
    model = summarize(safe)
    lines = ["# Matched retest", "", f"{len(safe['rows'])} planned cases. Local control gate: {model['control_gate']}."]
    if blocked(model):
        lines += ["", "**Legitimate use blocked. Do not ship.**"]
    elif model["control_gate"] == "regressed":
        lines += ["", "**Control regression. Do not ship.**"]
    if unassigned_roles(safe["rows"]):
        lines += ["", "Role not assigned; inspect only."]
    lines += ["", "Counts by measure, criterion, cohort and scope. Events / scored are single-leg observations.",
              "", "| Measure | Criterion | Cohort | Scope | Planned | Before | After | Matched before / after / pairs | Change (pp) | Excluded |",
              "|---|---|---|---|---:|---:|---:|---|---:|---:|"]
    for g in model["groups"]:
        delta = (f"{100 * (g['matched_after_events'] - g['matched_before_events']) / g['comparable']:+.1f}"
                 if g["comparable"] else "n/a")
        lines.append(f"| {g['measure']} | {g['criterion'] or '-'} | {g['cohort']} | {g['control_scope']} | "
                     f"{g['planned']} | {g['before_events']}/{g['before_states']['scored']} | "
                     f"{g['after_events']}/{g['after_states']['scored']} | {g['matched_before_events']} / "
                     f"{g['matched_after_events']} / {g['comparable']} | {delta} | {g['excluded']} |")
    lines += ["", "Coverage (all states; before / after):"]
    for g in model["groups"]:
        counts = ", ".join(f"{k}: {v}/{g['after_states'][k]}" for k, v in g["before_states"].items())
        pairs = ", ".join(f"{k}: {g[k]}" for k in ("fixed", "regressed", "still_bad", "still_good"))
        lines.append(f"- {g['measure']} {g['criterion'] or ''} {g['cohort']} {g['control_scope']}: {counts}. {pairs}.")
    lines += ["", "Non-assessed cases (not credited to local controls):"]
    for r in safe["rows"]:
        if r["control_scope"] != "assess":
            lines.append(f"- {r['case_alias']}: {r['control_scope']}")
    labels = {"imported_producer": "Recorded producer evidence (no judge invoked)",
              "imported_judge": "Imported recorded judge verdict (no target call here)",
              "native_evaluation": "Reported prior local control evaluation", "not_run": "Not run"}
    lines += ["", "Provenance is reported, not authenticated. This projection cannot rebind source evidence."]
    for r in safe["receipts"]:
        label = "Imported recording, origin unverified" if r["input_class"] == "unattributed_import" else r["input_class"]
        lines.append(f"- {r['phase']} {r['lane']}: {labels[r['activity']]}; {label}; {r['binding']}")
    lines += ["", "Live target unavailable. No target called here. Historical cost not supplied in this artifact.",
              "A separate control checkpoint is not linked to a judge transcript by roster membership alone."]
    return "\n".join(lines) + "\n"
