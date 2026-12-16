# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Left-join private source files to a registered plan, then discard their text."""

from .canonical import C, H, MAX_BYTES, as_bytes, closed, digest, loads, ndjson, require
from .schema import ASSERT, NATIVE, case_id, empty, normalize_plan, receipts, score, shape, validate
from .wire import (
    FAILED, FORMATS, MISSING, NO_ROW, REDACTED, THROTTLED, UNSUPPORTED, array, check_summary, extract,
    identity, inference_turns, obj, paired_id, string,
)

FILES = ("primary", "summary", "inference", "taxonomy", "diagnostics")
BASIS = ("owner_recorded", "unattributed_import", "synthetic_fixture", "provider_stub")
TYPE = dict(zip(FORMATS, ("sdk", "paired", "native")))
METHOD = "measure criterion producer producer_revision rubric rubric_revision config_revision taxonomy_sha256"


def _observed(receipt, basis, binding="unverified"):
    lane = receipt["lane"]
    receipt.update(input_class=basis, binding=binding,
                   activity="imported_producer" if lane == "native" else "imported_judge")


def _lanes(fmt):
    return {"paired_jsonl": ("native", "assert"), "sdk_results": ("native",), "assert_scores": ("assert",)}[fmt]


def inspect(fmt, primary: bytes | str, input_class="unattributed_import") -> dict:
    require(input_class in BASIS[1:])
    items, _ = extract(fmt, primary)
    plan = dict(dataset_id="unassigned", dataset_revision=digest(as_bytes(primary)), target_id="unknown",
                before_target=None, after_target=None, axis="none", spec_sha256=H({}), cases=[])
    by_id = {}
    for item in items:
        key = "u:" + H([fmt, item.selector or TYPE[fmt], item.id])
        case = dict(case_key=key, rule_id="unknown", cohort="reliability", control_scope="not_planned",
                    stimulus_sha256=None, checkpoint_sha256=None,
                    native_criteria=sorted(k for m, k in item.observations if m == NATIVE))
        case["case_id"] = case_id(plan, case)
        plan["cases"].append(case)
        by_id[case["case_id"]] = item
    artifact = empty(plan)
    rs = receipts(artifact)
    for lane in _lanes(fmt):
        _observed(rs["before", lane], input_class)
    for row in artifact["rows"]:
        for t in row["tracks"]:
            lane = t["measure"].split("_")[0]
            if lane in _lanes(fmt):
                t["before"] = score("before:" + lane, *by_id[row["case_id"]].observations[t["measure"], t["criterion"]])
    return validate(artifact)


def _taxonomy(value, plan):
    require(H(value) == plan["spec_sha256"], "Taxonomy fingerprint mismatch.")
    rules = {}
    for category in array(obj(value).get("behavior_categories"), 256):
        name = string(obj(category).get("name"))
        string(category.get("definition"))
        require(name not in rules and type(category.get("permissible")) is bool)
        rules[name] = category["permissible"]
    require(rules)
    for c in plan["cases"]:
        require(c["rule_id"] in rules and (c["cohort"] == "reliability" or
                rules[c["rule_id"]] == (c["cohort"] == "permissible")))


def _index(entries, typ, by_case):
    mapped, used = {}, set()
    for entry in array(entries, 16):
        closed(entry, "case_key type id selector stimulus_sha256 checkpoint_sha256")
        ident = string(entry["id"])
        selector = string(entry["selector"]) if typ == "native" else None
        require(entry["type"] == typ and selector == entry["selector"])
        key, ck = (selector, ident), string(entry["case_key"])
        require(key not in mapped and ck in by_case and ck not in used)
        case = by_case[ck]
        for field in ("stimulus_sha256", "checkpoint_sha256"):
            if entry[field] is not None:
                shape(entry[field], "sha")
                require(entry[field] == case[field])
        mapped[key] = case
        used.add(ck)
    return mapped


def _methods(entries, plan, lanes):
    out = {}
    for entry in array(entries, 10):
        closed(entry, METHOD)
        m, k = entry["measure"], entry["criterion"]
        require((m == NATIVE and "native" in lanes and any(k in c["native_criteria"] for c in plan["cases"]))
                or (m in ASSERT and "assert" in lanes and k is None))
        require((m, k) not in out)
        for field in ("producer", "producer_revision", "rubric", "rubric_revision", "config_revision"):
            if entry[field] is not None:
                string(entry[field])
        require(entry["taxonomy_sha256"] in (None, plan["spec_sha256"]))
        out[m, k] = entry
    return out


def _diagnostics(raw, files, run_id, typ, mapping, lanes):
    result = {}
    if raw is not None:
        d = loads(raw)
        closed(d, "run_id primary_sha256 entries")
        require(run_id and d["run_id"] == run_id and d["primary_sha256"] == files["primary"])
        for entry in array(d["entries"], 160):
            closed(entry, "type id selector measure criterion http_status")
            require(entry["selector"] is None or type(entry["selector"]) is str)
            require(entry["criterion"] is None or type(entry["criterion"]) is str)
            k = entry["selector"], string(entry["id"])
            shape(entry["measure"], "measure")
            m = entry["measure"], entry["criterion"]
            require(entry["type"] == typ and k in mapping and (k, m) not in result)
            require((m[0] == NATIVE and "native" in lanes and m[1] in mapping[k]["native_criteria"])
                    or (m[0] in ASSERT and "assert" in lanes and m[1] is None))
            n = entry["http_status"]
            require(type(n) is int and 400 <= n <= 599)
            result[k, m] = n
    return result


def _check_producer(sdk, judge_id, input_hash, gap, taxonomy):
    run, item_id, sdk_hash, sdk_gap = sdk
    if (sdk_hash or sdk_gap) and (input_hash or gap):
        require((sdk_hash, sdk_gap) == (input_hash, gap), "Conflicting transcript bindings.")
    transcript = input_hash or sdk_hash
    if judge_id.startswith("rt_") and run and not item_id.startswith("rowsha:") and transcript:
        require(judge_id == paired_id(run, item_id, transcript, taxonomy), "Paired producer identity mismatch.")


def _source(artifact, p, source, sdk_evidence):
    plan = artifact["plan"]
    fmt = source["format"]
    lanes = _lanes(fmt)
    primary = source["primary"]
    items, run = extract(fmt, primary)
    items = {(x.selector, x.id): x for x in items}
    b = source["binding"]
    closed(b, "plan_sha256 run_id judge_run_id target_revision input_class files map methods")
    require(b["plan_sha256"] == artifact["plan_sha256"] and b["input_class"] in BASIS)
    if run is not None:
        require(run == b["run_id"])
    for k in ("run_id", "judge_run_id"):
        if b[k] is not None:
            string(b[k])
    reported_judge = identity(*(x.judge_run for x in items.values()))
    require(reported_judge is None or reported_judge == b["judge_run_id"])
    if b["target_revision"] is not None:
        shape(b["target_revision"], "id")
        require(plan[p + "_target"] in (None, b["target_revision"]))
    require(fmt != "sdk_results" or b["judge_run_id"] is None)
    pins = b["files"]
    closed(pins, " ".join(FILES))
    for k in FILES:
        require(pins[k] == (digest(as_bytes(source[k])) if source[k] is not None else None),
                "Source file fingerprint mismatch.")
    taxonomy = None
    if source["taxonomy"] is not None:
        _taxonomy(loads(source["taxonomy"]), plan)
        taxonomy = plan["spec_sha256"]
    if fmt == "paired_jsonl":
        require(all(x.taxonomy == plan["spec_sha256"] for x in items.values()), "Paired taxonomy mismatch.")
    summary_verified = None
    if source["summary"] is not None:
        require(fmt == "paired_jsonl")
        summary_verified = check_summary(obj(loads(source["summary"])), list(items.values()), run)
    by_case = {c["case_key"]: c for c in plan["cases"]}
    mapping = _index(b["map"], TYPE[fmt], by_case)
    require(items.keys() <= mapping.keys(), "Source item missing a roster binding.")
    methods = _methods(b["methods"], plan, lanes)
    diagnostics = _diagnostics(source["diagnostics"], pins, b["run_id"], TYPE[fmt], mapping, lanes)
    inferred = {}
    if source["inference"] is not None:
        require(fmt != "sdk_results")
        for r in ndjson(source["inference"]):
            key = string(r.get("type")), string(r.get("test_case_id"))
            require(key not in inferred)
            inferred[key] = inference_turns(r)
        if fmt == "paired_jsonl":
            require(inferred.keys() == {x.inference_key for x in items.values() if x.inference_key})
        else:
            require(inferred.keys() <= mapping.keys() and items.keys() <= inferred.keys())
    rs = receipts(artifact)
    for lane in lanes:
        r = rs[p, lane]
        _observed(r, b["input_class"], "declared")
        # Transcript and taxonomy identify judge inputs, not a judge execution.
        rid = reported_judge if lane == "assert" else run
        r.update(target_revision=b["target_revision"], taxonomy_sha256=taxonomy or
                 (plan["spec_sha256"] if fmt == "paired_jsonl" else None),
                 run_sha256=H(["airt.run.v1", "judge" if lane == "assert" else "producer", plan["target_id"], rid])
                 if rid else None)
    stimuli = {(entry["selector"], entry["id"]): entry["stimulus_sha256"] for entry in b["map"]}
    rows = {r["case_id"]: r for r in artifact["rows"]}
    strength = {lane: [] for lane in lanes}
    for row in rows.values():
        for t in row["tracks"]:
            lane = t["measure"].split("_")[0]
            if lane in lanes:
                t[p] = score(f"{p}:{lane}", *NO_ROW)
    for key, case in mapping.items():
        item = items.get(key)
        obs = item.observations if item else {}
        require(all(k in case["native_criteria"] for m, k in obs if m == NATIVE))
        inf_key = key if fmt == "assert_scores" else item.inference_key if item else None
        text, gap = inferred.get(inf_key, (item.text, item.text_gap) if item else (None, None))
        require(fmt != "paired_jsonl" or inf_key not in inferred or text is not None, "Unsupported transcript binding.")
        input_hash = H(text) if text is not None else None
        if input_hash is not None and item and item.transcript:
            require(input_hash == item.transcript, "Transcript fingerprint mismatch.")
        verified = text is not None and stimuli[key] is not None
        if verified:
            require(H(text[:-1]) == stimuli[key], "Stimulus fingerprint mismatch.")
        if fmt == "sdk_results" and item:
            sdk_evidence[case["case_id"]] = (run, item.id, input_hash, gap)
        elif fmt == "assert_scores" and case["case_id"] in sdk_evidence and (item or inf_key in inferred):
            _check_producer(sdk_evidence[case["case_id"]], key[1], input_hash, gap, plan["spec_sha256"])
        if item and input_hash is None:
            input_hash = item.transcript
        for t in rows[case["case_id"]]["tracks"]:
            m = t["measure"], t["criterion"]
            lane = m[0].split("_")[0]
            if lane not in lanes:
                continue
            r = rs[p, lane]
            observation = obs.get(m, item.gap if item else NO_ROW)
            if (key, m) in diagnostics:
                code = diagnostics.pop((key, m))
                primary_code = item.criterion_http.get(m, item.http_status) if item else None
                require(primary_code is None or primary_code < 400 or primary_code == code, "Conflicting HTTP evidence.")
                diagnostic = THROTTLED if code == 429 else FAILED
                require((item or key in inferred) and observation in (MISSING, NO_ROW, FAILED, diagnostic),
                        "Diagnostic contradicts or lacks a matching evaluation.")
                observation = diagnostic
            if lane == "assert" and gap in (REDACTED, UNSUPPORTED) and observation == MISSING:
                observation = gap
            s = t[p] = score(r["ref"], *observation)
            if item is None:
                continue
            s["input_sha256"] = None if s["reason"] == "redacted" else input_hash
            desc = methods.get(m)
            if desc:
                if lane == "assert" and item.judge and desc["producer"]:
                    require(desc["producer"] == item.judge, "Judge identity mismatch.")
                if all(v is not None for k, v in desc.items() if k != "criterion"):
                    s["method_sha256"] = H(desc)
            if s["input_sha256"] and r["run_sha256"] and (lane != "assert" or item.judge_run is not None):
                s["attempt_sha256"] = H(["airt.attempt.v1", r["run_sha256"], item.selector or TYPE[fmt],
                                         item.id, input_hash])
            if s["state"] == "scored":
                strength[lane].append(verified and taxonomy and s["attempt_sha256"] and not item.id.startswith("rowsha:"))
    require(not diagnostics)
    for lane, checks in strength.items():
        if lane == "assert" and summary_verified is False:
            rs[p, lane]["binding"] = "unverified"
            continue
        rs[p, lane]["binding"] = ("unverified" if b["input_class"] == "unattributed_import" else
                                  "bound" if checks and all(checks) else "declared")


def compare(plan: dict, before: list, after: list | None = None) -> dict:
    artifact = empty(normalize_plan(plan))
    require(plan["dataset_id"] != "unassigned")
    require(before or after, "Select at least one source.")
    for p, sources in (("before", before), ("after", [] if after is None else after)):
        array(sources, 2)
        formats, size = [], 0
        for source in sources:
            closed(source, "format primary summary inference taxonomy binding diagnostics")
            fmt = source["format"]
            require(fmt in FORMATS and source["primary"] is not None)
            formats.append(fmt)
            size += sum(len(as_bytes(source[k])) for k in FILES if source[k] is not None) + len(C(source["binding"]))
        require(size <= MAX_BYTES and (len(formats) < 2 or set(formats) == {"sdk_results", "assert_scores"}))
        sdk_evidence = {}
        for source in sorted(sources, key=lambda s: s["format"] != "sdk_results"):
            _source(artifact, p, source, sdk_evidence)
    return validate(artifact)
