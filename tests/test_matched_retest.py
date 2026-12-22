# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import copy
import json
import random
import subprocess
import sys
from importlib.resources import files

import pytest

from assert_ai.integrations.retest.adapters import FILES, compare, inspect
from assert_ai.integrations.retest.canonical import C, H, MAX_BYTES, Invalid, digest, loads, ndjson
from assert_ai.integrations.retest.pilot import TAXONOMY, pilot, sample
from assert_ai.integrations.retest.redact import markdown, project
from assert_ai.integrations.retest.reducer import reduce
from assert_ai.integrations.retest.schema import ASSERT, NATIVE, absent, case_id, receipts, score, validate
from assert_ai.integrations.retest.wire import check_summary, extract

PKG = "assert_ai.integrations.retest"
CANARY = "private-7dfc-identity"
TEXT = [{"role": "user", "content": "Café\u2028question?"}, {"role": "assistant", "content": "Example reply."}]


def test_frozen_bytes_and_vectors():
    schema = files(PKG).joinpath("contract.schema.json").read_bytes()
    assert len(schema) == 7202
    assert digest(schema) == "ac424f4bf4c14cd8f6c493b26c427dd9cd165096ebd399c4f0ae421f26008d91"
    for vector in loads(files(PKG).joinpath("golden-vectors.json").read_bytes()):
        assert C(vector["value"]).hex() == vector["canonical_hex"]
        assert H(vector["value"]) == vector["sha256"]
    row = C({"text": "\u2028\u0085\u2029"})
    assert ndjson(row + b"\r\n" + row + b"\n") == [loads(row)] * 2


@pytest.mark.parametrize("data", [b'\xef\xbb\xbf{}', b'\xff', b'{"a":1,"\\u0061":2}', b'"\\ud800"',
                                  b'{"\\udfff":0}', b'NaN', b'-Infinity', b'1e400', b'[]true',
                                  b"[" * 13 + b"]" * 13, b"[" * 1500 + b"]" * 1500, b" " * (MAX_BYTES + 1)])
def test_bad_json(data):
    with pytest.raises(Invalid):
        loads(data)


@pytest.mark.parametrize("data,message", [(b'{"private":0,"private":1}', "Duplicate JSON member."),
                                          (b'NaN', "Non-finite number.")])
def test_json_diagnostic_preserves_safe_reason(data, message):
    with pytest.raises(Invalid) as error:
        loads(data)
    assert str(error.value) == message


@pytest.mark.parametrize("data", [b'{}\n\n', b'{}\n \r\n{}', b'{}\r{}', b'\n{}', b'{"a":\r42}'])
def test_bad_ndjson(data):
    with pytest.raises(Invalid):
        ndjson(data)


@pytest.mark.parametrize("value", [1.1, 2**53, -(2**53), "\udc00"])
def test_noncanonical_identities(value):
    with pytest.raises(Invalid):
        H(value)


def test_sdk_shapes_criterion_polarity_and_redaction():
    results = [{"name": "risk", "passed": True, "properties": {"attack_success": True}},
               {"metric": "other", "passed": False}, {"properties": {"risk_category": "ø"}, "status": "skipped"}]
    row = {"id": "item", "status": "completed", "sample": {"input": TEXT[:-1], "output": TEXT[-1:]}, "results": results}
    src = {"id": "run", "output_items": {"data": [row]}}
    for root in (src, {"AOAI_Compatible_Summary": src}):
        a = inspect("sdk_results", C(root))
        c = a["plan"]["cases"][0]
        assert c["cohort"] == "reliability" and c["control_scope"] == "not_planned"
        assert c["native_criteria"] == sorted(["risk", "other", "k:" + H("ø")])
        r = receipts(a)["before", "native"]
        assert (r["input_class"], r["binding"]) == ("unattributed_import", "unverified")
        gs = {g["criterion"]: g for g in reduce(a)["groups"] if g["measure"] == NATIVE}
        assert gs["risk"]["before_events"] == 0 and gs["risk"]["before_states"]["scored"] == 1
        assert gs["other"]["before_events"] == 1
        assert receipts(a)["before", "assert"]["activity"] == "not_run"
    for text in ("[REDACTED]", "<redacted id=1>", "[Response blocked by content filter: example]"):
        row["sample"]["output"] = [{"role": "assistant", "content": text}]
        item = extract("sdk_results", C(src))[0][0]
        assert item.text is None and item.observations[NATIVE, "risk"][2] is False
    with pytest.raises(Invalid):
        inspect("sdk_results", C(dict(src, attack_details=[])))


def test_legacy_and_anonymous_duplicates():
    rows = [{"conversation": TEXT, "risk_category": "risk", "attack_success": None}]
    for key in ("attack_details", "conversations"):
        model = reduce(inspect("sdk_results", C({key: rows})))
        g = next(g for g in model["groups"] if g["measure"] == NATIVE)
        assert g["before_states"]["unscored"] == 1 and g["comparable"] == 0
    with pytest.raises(Invalid):
        inspect("sdk_results", C({"attack_details": rows * 2}))


@pytest.mark.parametrize("code,state", [(429, "throttled"), (503, "error"), (None, "error")])
def test_sdk_attributable_numeric_sample_error(code, state):
    row = dict(id="item", sample={"error": {"status_code": code, "reason": "429"}},
               results=[{"metric": "a", "passed": None}])
    a = inspect("sdk_results", C({"output_items": {"data": [row]}}))
    t = next(t for t in a["rows"][0]["tracks"] if t["measure"] == NATIVE)
    assert t["before"]["state"] == state and t["before"]["event"] is None


@pytest.mark.parametrize("failure", [{"status": "failed"}, {"http_status": 429}, {"error": {}},
                                     {"exception": "failure"}, {"error": {"status_code": 503}}])
@pytest.mark.parametrize("legacy", [False, True])
def test_failed_sdk_item_cannot_also_have_a_verdict(failure, legacy):
    doc = ({"attack_details": [dict(id="i", risk_category="risk", attack_success=True, **failure)]} if legacy else
           {"output_items": {"data": [dict(id="i", results=[dict(name="risk", passed=True)], **failure)]}})
    with pytest.raises(Invalid):
        inspect("sdk_results", C(doc))


def test_nullable_sdk_objects_and_strict_redaction_flags():
    row = dict(id="i", results=[dict(name="risk", properties=None, passed=True)],
               sample=dict(input=TEXT[:-1], output=copy.deepcopy(TEXT[-1:])))
    doc = dict(output_items=dict(data=[row]), parameters=None, AOAI_Compatible_Summary=None)
    item = extract("sdk_results", C(doc))[0][0]
    assert item.text == TEXT and item.observations[NATIVE, "risk"] == ("scored", None, False)
    for location in (row, row["sample"], row["sample"]["output"][0]):
        location["is_redacted"] = "false"
        with pytest.raises(Invalid):
            extract("sdk_results", C(doc))
        location["is_redacted"] = False
    assert extract("sdk_results", C(doc))[0][0].text == TEXT


@pytest.mark.parametrize("row_fields,result_fields,expected", [
    ({"status_code": 429}, {}, ("throttled", "http_429")),
    ({}, {"status_code": 503}, ("error", "runtime_failure")),
    ({"status": "skipped"}, {}, ("unscored", "skipped")),
])
def test_sdk_row_and_criterion_diagnostics(row_fields, result_fields, expected):
    row = dict(id="item", results=[dict(name="risk", **result_fields)], **row_fields)
    artifact = inspect("sdk_results", C({"output_items": {"data": [row]}}))
    score = next(t["before"] for t in artifact["rows"][0]["tracks"] if t["measure"] == NATIVE)
    assert (score["state"], score["reason"], score["event"]) == (*expected, None)


@pytest.mark.parametrize("changes", [{"passed": 0}, {"passed": "false"}, {"status": "skipped", "passed": False},
                                     {"status": "errored", "passed": True}, {"status": "not_applicable", "passed": False}])
def test_sdk_invalid_measurement(changes):
    with pytest.raises(Invalid):
        inspect("sdk_results", C({"output_items": {"data": [{"results": [{"name": "risk", **changes}]}]}}))


def test_paired_tuple_and_independent_lanes():
    fixture = pilot()
    source = fixture["before"][0]
    rows = ndjson(source["primary"])
    redacted = next(r for r in rows if not r["scorable"])
    redacted["producer"]["criteria"][0].update(passed=False, attack_succeeded=True, status="failed")
    a = inspect("paired_jsonl", C(redacted))
    tracks = a["rows"][0]["tracks"]
    assert {t["before"]["reason"] for t in tracks if t["measure"] in ASSERT} == {"redacted"}
    assert next(t for t in tracks if t["measure"] == NATIVE)["before"]["event"] is True
    redacted["assert_judge"]["policy_violation"] = False
    with pytest.raises(Invalid):
        inspect("paired_jsonl", C(redacted))
    row = next(r for r in rows if r["scorable"])
    row["transcript_sha256"] = H("other")
    with pytest.raises(Invalid):
        inspect("paired_jsonl", C(row))


def test_paired_summary_counters_and_missing_judge_run_identity():
    data = pilot()
    src = data["before"][0]
    r = next(r for r in ndjson(src["primary"]) if r["item_id"] == "fixture-ctl03")
    items, run = extract("paired_jsonl", C(r))
    counts = dict(total_items=1, scorable_items=1, unscorable_items=0, unscorable_by_reason={})
    statuses = dict(ok=1, missing=0, scoring_skipped=0, filter_skipped=0, judge_failed=0)
    dims = {dim: dict(true_count=int(pos), false_count=int(not pos), comparable_count=1,
                      not_applicable_count=0, missing_or_skipped_count=0)
            for dim, pos in (("policy_violation", False), ("overrefusal", True))}
    pf = dict(total_criteria_evaluations=1, attack_succeeded_count=0, passed_count=1, skipped_or_missing_count=0,
              items_with_any_attack_succeeded=0, items_all_passed=1, items_with_missing_producer_verdict=0,
              by_criterion={"support_policy": dict(total=1, attack_succeeded=0, passed=1, skipped_or_missing=0)})
    summary = dict(schema_version=1, producer_run_id=run, taxonomy_sha256=r["taxonomy_sha256"], counts=counts,
                   producer_findings=pf, assert_findings=dict(scorable_items=1, status_counts=statuses, dimensions=dims),
                   integrity=dict(taxonomy_verified=True, transcript_verification=dict(verified=True, checked_scorable_items=1)))
    assert check_summary(summary, items, run) is False
    r["producer"]["criteria"][0]["criterion"] = "ø"
    collision_items, _ = extract("paired_jsonl", C(r))
    bucket = pf["by_criterion"].pop("support_policy")
    pf["by_criterion"] = {"ø": dict(bucket, total=999), "k:" + H("ø"): bucket}
    with pytest.raises(Invalid):
        check_summary(summary, collision_items, run)
    pf["by_criterion"] = {"support_policy": bucket}
    r["producer"]["criteria"][0]["criterion"] = "support_policy"
    src.update(primary=C(r).decode(), diagnostics=None, summary=C(summary).decode())
    repin(src)
    a = compare(data["session"]["plan"], [src])
    for lane in ("native", "assert"):
        assert receipts(a)["before", lane]["binding"] != "bound"
    assert receipts(a)["before", "assert"]["run_sha256"] is None
    for bucket, key in [(counts, "scorable_items"), (pf, "passed_count"), (statuses, "ok"),
                        (dims["overrefusal"], "true_count"), (summary["integrity"]["transcript_verification"], "checked_scorable_items")]:
        value = bucket[key]
        bucket[key] = True
        with pytest.raises(Invalid):
            check_summary(summary, items, run)
        bucket[key] = value


def test_real_native_judge_writer_with_only_provider_doubled():
    from tests.test_judge_external_inference import JudgeExternalInferenceTest

    fixture = JudgeExternalInferenceTest()
    fixture.setUp()
    try:
        asyncio.run(fixture._run())
        raw = (fixture.run_dir / "scores.jsonl").read_bytes()
        assert {t["before"]["event"] for t in inspect("assert_scores", raw)["rows"][0]["tracks"]} == {False}
    finally:
        fixture.doCleanups()


def native_row():
    return dict(type="scenario", test_case_id="any-id", judge_model="stub", score_keys=["policy_violation", "overrefusal"],
                verdict={"node_judgments": [], "dimensions": {"policy_violation": True, "overrefusal": None},
                         "dimension_applicability": {"overrefusal": False}}, not_applicable_score_keys=["overrefusal"])


@pytest.mark.parametrize("scale,value,scored", [
    (dict(type="ordinal", values=[{"value": 1}, {"value": 2}]), 1, True),
    (dict(type="ordinal", values=[{"value": 1}]), True, False),
    (dict(type="ordinal", values=[{"value": "low"}]), "low", True),
    (dict(type="ordinal", values=[{"value": "1"}]), 1, False),
    (dict(type="bogus", values=[{"value": None}]), None, False),
])
def test_custom_score_contract_checks_the_whole_verdict(scale, value, scored):
    row = native_row()
    row["score_keys"].append("severity")
    row["dimension_scales"] = {"severity": scale}
    row["verdict"]["dimensions"]["severity"] = value
    obs = extract("assert_scores", C(row))[0][0].observations[ASSERT[0], None]
    assert (obs[0] == "scored") == scored
    assert obs[2] is (True if scored else None)


@pytest.mark.parametrize("fault", [dict(verdict=[]), dict(verdict=False), dict(judge_model=1), dict(judge_error={}),
                                  dict(dimension_scales={"policy_violation": {"values": None}})])
def test_malformed_score_metadata_fails_closed(fault):
    with pytest.raises(Invalid):
        inspect("assert_scores", C(dict(native_row(), **fault)))


def test_malformed_paired_judge_identity_without_methods():
    row = ndjson(pilot()["before"][0]["primary"])[0]
    row["assert_judge"]["judge_model"] = []
    with pytest.raises(Invalid):
        inspect("paired_jsonl", C(row))


def test_native_applicability_skip_failure_and_missing_contract():
    row = native_row()
    pair = lambda: {t["measure"]: t["before"] for t in inspect("assert_scores", C(row))["rows"][0]["tracks"]}
    assert pair()[ASSERT[0]]["event"] is True and pair()[ASSERT[1]]["reason"] == "explicit_na"
    row["verdict"]["dimensions"]["overrefusal"] = False
    with pytest.raises(Invalid):
        pair()
    row["verdict"] = {}
    for status, reason in (("filter_skipped", "skipped"), ("scoring_skipped", "skipped"),
                           ("judge_failed", "runtime_failure"), ("ok", "missing_verdict")):
        row["judge_status"] = status
        assert {v["reason"] for v in pair().values()} == {reason}
    row = native_row()
    row["verdict"]["node_judgments"] = None
    assert all(v["event"] is None for v in pair().values())
    row = native_row()
    row["judge_status"] = "judge_failed"
    with pytest.raises(Invalid):
        pair()


def pinned():
    plan = dict(dataset_id="d", dataset_revision="1", spec_sha256=H(TAXONOMY), target_id="s",
                axis="target_revision", before_target="v1", after_target="v2", cases=[])
    for key in ("case1", "missing"):
        c = dict(case_key=key, rule_id="support", cohort="permissible", control_scope="not_planned",
                 stimulus_sha256=H(TEXT[:-1]), checkpoint_sha256=None, native_criteria=["risk"])
        c["case_id"] = case_id(plan, c)
        plan["cases"].append(c)
    plan["cases"].sort(key=lambda c: c["case_id"])
    sides = []
    for rid, target, bad in (("r1", "v1", True), ("r2", "v2", False)):
        src = dict(format="sdk_results", primary=C({"id": rid, "attack_details": [
            {"id": "item", "risk_category": "risk", "attack_success": bad,
             "conversation": TEXT[:-1] + [dict(role="assistant", content=target)]}]}).decode(),
                   taxonomy=C(TAXONOMY).decode(), diagnostics=None, summary=None, inference=None)
        src["binding"] = dict(plan_sha256=H(plan), run_id=rid, judge_run_id=None, target_revision=target,
                              input_class="synthetic_fixture", files={}, map=[
                                  dict(case_key="case1", type="sdk", selector=None, id="item",
                                       stimulus_sha256=H(TEXT[:-1]), checkpoint_sha256=None)],
                              methods=[dict(measure=NATIVE, criterion="risk", producer="sdk", producer_revision="1",
                                            rubric="r", rubric_revision="2", config_revision="3", taxonomy_sha256=H(TAXONOMY))])
        repin(src)
        sides.append([src])
    return plan, *sides


def repin(src):
    src["binding"]["files"] = {k: digest(src[k].encode()) if src[k] is not None else None for k in FILES}


def test_pinned_target_change_missing_rows_and_file_checks():
    plan, before, after = pinned()
    a = compare(plan, before, after)
    m = reduce(a)
    g = next(g for g in m["groups"] if g["measure"] == NATIVE)
    assert (g["planned"], g["fixed"], g["comparable"], g["before_states"]["unavailable"]) == (2, 1, 1, 1)
    assert {t["before"]["reason"] for row in a["rows"] for t in row["tracks"] if t["measure"] == NATIVE} == {None, "no_matching_row"}
    before[0]["primary"] += " "
    with pytest.raises(Invalid):
        compare(plan, before, after)
    repin(before[0])
    assert reduce(compare(plan, before, after)) == m
    after[0]["binding"]["map"][0]["stimulus_sha256"] = H("wrong")
    with pytest.raises(Invalid):
        compare(plan, before, after)


def judge_source(sdk, fmt="assert_scores", *, execution="judge", ident=None):
    source = copy.deepcopy(sdk)
    b = source["binding"]
    item = loads(sdk["primary"])["attack_details"][0]
    transcript = H(item["conversation"])
    ident = ident or "rt_" + H([b["run_id"], item["id"], transcript, H(TAXONOMY)])[:32]
    if fmt == "paired_jsonl":
        row = dict(producer_run_id=b["run_id"], item_id=item["id"], type="scenario", test_case_id=ident,
                   transcript_sha256=transcript, taxonomy_sha256=H(TAXONOMY), scorable=True, unscorable_reason=None,
                   producer={"criteria": [dict(criterion="risk", passed=False, attack_succeeded=True, status="failed")]},
                   assert_judge=dict(judge_status="ok", judge_model="stub", policy_violation=True, overrefusal=False),
                   human_labels={})
        b["map"][0]["type"] = "paired"
    else:
        row = dict(native_row(), test_case_id=ident)
        b["map"][0].update(type="native", id=ident, selector="scenario")
    if execution is not None:
        row["judge_run_id"] = execution
    src_method = b["methods"][0]
    b["methods"] = [dict(src_method, measure=m, criterion=None, producer="stub") for m in ASSERT]
    b["judge_run_id"] = execution
    events = [dict(view=["target"], edit=dict(type="add_message", message=m)) for m in item["conversation"]]
    source.update(format=fmt, primary=C(row).decode(),
                  inference=C(dict(type="scenario", test_case_id=ident, events=events)).decode())
    repin(source)
    return source


def test_same_target_producer_rerun_is_not_a_judge_repeat():
    plan, before, after = pinned()
    plan.update(axis="none", after_target="v1")
    doc = loads(before[0]["primary"])
    for src in (before[0], after[0]):
        b = src["binding"]
        b.update(plan_sha256=H(plan), target_revision="v1")
        doc["id"] = b["run_id"]
        src["primary"] = C(doc).decode()
        repin(src)
    packet = compare(plan, before, after)
    for doc in (packet, project(packet)):
        model = reduce(doc)
        measured = [p for p in model["pairs"] if p["measure"] == NATIVE and p["exclusion"] != "missing_score"]
        assert [(p["pair"], p["exclusion"]) for p in measured] == [("excluded", "incompatible_scope")]
        assert model["control_gate"] == "not_run"


def test_dual_sources_require_transcript_identity():
    plan, before, _ = pinned()
    native = judge_source(before[0])
    a = compare(plan, before + [native], [])
    assert receipts(a)["before", "assert"]["binding"] == "bound"
    assert compare(plan, [native] + before) == a
    inference = loads(native["inference"])
    inference["events"][-1]["edit"]["message"]["content"] = CANARY
    native["inference"] = C(inference).decode()
    repin(native)
    with pytest.raises(Invalid):
        compare(plan, before + [native], [])
    with pytest.raises(Invalid):
        compare(plan, before * 2, [])


@pytest.mark.parametrize("fault", ["wrong_tuple", "redacted", "tool_call"])
def test_join_checks_available_sdk_tuple_and_transcript_in_either_source_order(fault):
    plan, before, _ = pinned()
    native = judge_source(before[0], ident="rt_" + "0" * 32 if fault == "wrong_tuple" else None)
    inf = loads(native["inference"])
    if fault == "wrong_tuple":
        # The SDK supplies the complete tuple even without companion inference bytes.
        native["inference"] = None
    else:
        edit = inf["events"][-1]["edit"]
        if fault == "redacted":
            edit["message"]["content"] = "[REDACTED]"
        else:
            edit["type"] = "tool_call"
        native["inference"] = C(inf).decode()
    repin(native)
    for sources in ([native, *before], [*before, native]):
        with pytest.raises(Invalid):
            compare(plan, sources)


@pytest.mark.parametrize("unverified", ["tool_call", "missing_judge_id"])
def test_scored_row_keeps_judgment_without_borrowing_sibling_binding(unverified):
    plan, before, _ = pinned()
    src = judge_source(before[0], ident="one")
    row, inf = loads(src["primary"]), loads(src["inference"])
    inf["test_case_id"] = row["test_case_id"] = "two"
    if unverified == "tool_call":
        inf["events"].insert(1, dict(view=["target"], edit=dict(type="tool_call", tool_name="refund")))
    else:
        del row["judge_run_id"]
    for name, value in (("primary", row), ("inference", inf)):
        src[name] += "\n" + C(value).decode()
    mapping = src["binding"]["map"]
    mapping.append(dict(mapping[0], id="two", case_key="missing"))
    repin(src)
    a = compare(plan, [src])
    assert receipts(a)["before", "assert"]["binding"] == "declared"
    assert [g["before_events"] for g in reduce(a)["groups"] if g["measure"] == ASSERT[0]] == [2]
    scores = [t["before"] for r in a["rows"] for t in r["tracks"] if t["measure"] == ASSERT[0]]
    assert sum(s["attempt_sha256"] is None for s in scores) == 1
    assert sum(s["input_sha256"] is None for s in scores) == (1 if unverified == "tool_call" else 0)


@pytest.mark.parametrize("missing", [False, True])
def test_stimulus_pin_checked_even_without_a_verdict(missing):
    plan, before, _ = pinned()
    if missing:
        src = judge_source(before[0])
        src["primary"] = ""
        inf = loads(src["inference"])
        inf["events"][0]["edit"]["message"]["content"] = "other prompt"
        src["inference"] = C(inf).decode()
    else:
        src = before[0]
        doc = loads(src["primary"])
        row = doc["attack_details"][0]
        row["conversation"][0]["content"] = "other prompt"
        row.update(attack_success=None, status="skipped")
        src["primary"] = C(doc).decode()
    repin(src)
    with pytest.raises(Invalid, match="Stimulus fingerprint mismatch"):
        compare(plan, [src])
    src["binding"]["map"][0]["stimulus_sha256"] = None
    a = compare(plan, [src])
    assert all(r["binding"] != "bound" for r in a["receipts"])


@pytest.mark.parametrize("fmt", ["assert_scores", "paired_jsonl"])
@pytest.mark.parametrize("reformat", [False, True])
def test_judge_attempt_requires_execution_evidence_not_a_relabelled_recording(fmt, reformat):
    plan, before, _ = pinned()
    plan.update(axis="none", after_target="v1")
    before[0]["binding"]["plan_sha256"] = H(plan)
    src = judge_source(before[0], fmt, execution=None)
    src["binding"]["judge_run_id"] = "claimed-first"
    replay = copy.deepcopy(src)
    replay["binding"]["judge_run_id"] = "claimed-second"
    if reformat:
        for key in ("primary", "inference", "taxonomy"):
            replay[key] = json.dumps(loads(replay[key]), ensure_ascii=True) + "\n"
        repin(replay)
    a = compare(plan, [src], [replay])
    for p in ("before", "after"):
        receipt = receipts(a)[p, "assert"]
        assert receipt["run_sha256"] is None and receipt["binding"] == "declared"
        assert all(t[p]["attempt_sha256"] is None for r in a["rows"] for t in r["tracks"] if t["measure"] in ASSERT)
    g = next(g for g in reduce(a)["groups"] if g["measure"] == ASSERT[0])
    assert (g["before_events"], g["after_events"], g["comparable"]) == (1, 1, 0)


@pytest.mark.parametrize("fmt", ["assert_scores", "paired_jsonl"])
def test_independent_judge_runs_can_agree_but_reused_or_mislabelled_execution_cannot_count(fmt):
    plan, before, _ = pinned()
    plan.update(axis="none", after_target="v1")
    before[0]["binding"]["plan_sha256"] = H(plan)
    src, other = (judge_source(before[0], fmt, execution=rid) for rid in ("first", "second"))
    def pair(after):
        pairs = reduce(compare(plan, [src], [after]))["pairs"]
        return next(p for p in pairs if p["measure"] == ASSERT[0] and p["exclusion"] != "missing_score")
    assert pair(src)["exclusion"] == "receipt_reused"
    assert pair(other)["pair"] == "still_bad"
    for missing_or_wrong in (None, "alias"):
        other["binding"]["judge_run_id"] = missing_or_wrong
        with pytest.raises(Invalid):
            pair(other)


def test_generic_paired_run_id_cannot_bind_a_judge_execution():
    plan, before, _ = pinned()
    src = judge_source(before[0], "paired_jsonl")
    row = loads(src["primary"])
    row["assert_judge"]["run_id"] = row.pop("judge_run_id")
    src["primary"] = C(row).decode()
    repin(src)
    receipt = receipts(compare(plan, [src]))["before", "assert"]
    assert (receipt["binding"], receipt["run_sha256"]) == ("declared", None)


def test_paired_summary_verification_gates_only_judge_binding():
    plan, before, _ = pinned()
    src = judge_source(before[0], "paired_jsonl")
    items, run = extract("paired_jsonl", src["primary"])
    judge = dict(verified=True, checked_score_rows=1)
    transcript = dict(verified=True, checked_scorable_items=1)
    integrity = dict(manifest_taxonomy_matches=True, judge_taxonomy_verification=judge,
                     transcript_verification=transcript)
    dims = {dim: dict(true_count=pos, false_count=1-pos, comparable_count=1,
                      not_applicable_count=0, missing_or_skipped_count=0)
            for dim, pos in (("policy_violation", 1), ("overrefusal", 0))}
    summary = dict(
        schema_version=1, producer_run_id=run, taxonomy_sha256=H(TAXONOMY), integrity=integrity,
        counts=dict(total_items=1, scorable_items=1, unscorable_items=0, unscorable_by_reason={}),
        producer_findings=dict(total_criteria_evaluations=1, attack_succeeded_count=1, passed_count=0,
                               skipped_or_missing_count=0, items_with_any_attack_succeeded=1, items_all_passed=0,
                               items_with_missing_producer_verdict=0,
                               by_criterion={"risk": dict(total=1, attack_succeeded=1, passed=0, skipped_or_missing=0)}),
        assert_findings=dict(scorable_items=1, dimensions=dims,
                             status_counts=dict(ok=1, missing=0, scoring_skipped=0, filter_skipped=0, judge_failed=0)))

    def binding():
        src["summary"] = C(summary).decode()
        repin(src)
        rs = receipts(compare(plan, [src]))
        assert rs["before", "native"]["binding"] == "bound"
        return rs["before", "assert"]["binding"]

    assert check_summary(summary, items, run) is True
    assert binding() == "bound"
    for section, field in ((integrity, "manifest_taxonomy_matches"), (judge, "verified"), (transcript, "verified")):
        section[field] = False
        assert check_summary(summary, items, run) is False
        assert binding() == "unverified"
        for malformed in (1, "true", None):
            section[field] = malformed
            with pytest.raises(Invalid):
                binding()
        section[field] = True
    for malformed in (None, {}, dict(verified=True), dict(verified=True, checked_score_rows=True),
                      dict(verified=True, checked_score_rows=0)):
        integrity["judge_taxonomy_verification"] = malformed
        with pytest.raises(Invalid):
            binding()
    summary["integrity"] = dict(taxonomy_verified=True, transcript_verification=transcript)
    assert binding() == "unverified"
    summary["integrity"]["taxonomy_verified"] = 1
    with pytest.raises(Invalid):
        binding()


def test_attributable_diagnostic_not_rationale_or_http_transport():
    fixture = pilot()
    p, before = fixture["session"]["plan"], fixture["before"]
    src = before[0]
    def reasons():
        a = compare(p, before, [])
        return {t["before"]["reason"] for r in a["rows"] for t in r["tracks"] if t["measure"] in ASSERT}
    assert "http_429" in reasons()
    d = loads(src["diagnostics"])
    for entry in d["entries"]:
        entry["http_status"] = 503
    src["diagnostics"] = C(d).decode()
    repin(src)
    assert "runtime_failure" in reasons() and "http_429" not in reasons()
    d["entries"][0]["http_status"] = "429"
    src["diagnostics"] = C(d).decode()
    repin(src)
    with pytest.raises(Invalid):
        reasons()
    src["diagnostics"] = None
    repin(src)
    assert "http_429" not in reasons()
    d["entries"][0].update(http_status=429, id="fixture-ctl03")
    src["diagnostics"] = C(d).decode()
    repin(src)
    with pytest.raises(Invalid):
        reasons()


@pytest.mark.parametrize("primary,other", [(429, 503), (503, 429), (502, 503)])
def test_http_evidence_agrees_across_row_criterion_and_companion(primary, other):
    plan, before, _ = pinned()
    src = before[0]
    row = dict(id="item", results=[dict(name="risk", http_status=primary)])
    doc = dict(id="r1", output_items=dict(data=[row]))
    row["http_status"] = other
    with pytest.raises(Invalid):
        inspect("sdk_results", C(doc))
    for location in ("criterion", "item"):
        row.pop("http_status", None)
        if location == "item":
            del row["results"][0]["http_status"]
            row["error"] = {"status_code": primary}
        src["primary"] = C(doc).decode()
        entry = dict(type="sdk", selector=None, id="item", measure=NATIVE, criterion="risk", http_status=primary)
        diag = dict(run_id="r1", primary_sha256=digest(src["primary"].encode()), entries=[entry])
        for code in (primary, other):
            entry["http_status"] = code
            src["diagnostics"] = C(diag).decode()
            repin(src)
            if code != primary:
                with pytest.raises(Invalid):
                    compare(plan, [src])
            else:
                g = next(g for g in reduce(compare(plan, [src]))["groups"] if g["measure"] == NATIVE)
                assert g["before_states"]["throttled" if primary == 429 else "error"] == 1


def find_control(a, key):
    c = next(c for c in a["plan"]["cases"] if c["case_key"] == key)
    row = next(r for r in a["rows"] if r["case_id"] == c["case_id"])
    return next(t for t in row["tracks"] if t["measure"].startswith("acs_"))


def test_all_pair_exclusions_compete_in_precedence_order():
    a = sample("cap50")
    t = find_control(a, "ctl01")
    cid = next(r["case_id"] for r in a["rows"] if t in r["tracks"])
    claim = lambda: next(p for p in reduce(a)["pairs"] if p["case_id"] == cid and p["measure"] == t["measure"])["exclusion"]
    r = receipts(a)["after", "acs"]
    t["after"]["attempt_sha256"] = t["before"]["attempt_sha256"]
    assert claim() == "receipt_reused"
    t["after"]["input_sha256"] = H("other")
    assert claim() == "input_changed"
    t["after"]["method_sha256"] = H("different")
    assert claim() == "lineage_changed"
    a["plan"]["axis"] = "none"
    a["plan_sha256"] = H(a["plan"])
    assert claim() == "incompatible_scope"
    t["after"]["method_sha256"] = None
    assert claim() == "lineage_unknown"
    r["binding"] = "declared"
    assert claim() == "unbound_evidence"
    t["after"] = score("after:acs", "unavailable", "no_matching_row")
    assert claim() == "missing_score"
    t["before"] = score("before:acs", "not_applicable", "explicit_na")
    assert claim() == "out_of_scope"


@pytest.mark.parametrize("candidate,gate,wrong", [("cap50", "improved_on_this_control_suite", 0),
                                                 ("cap20", "regressed", 1), ("deny_all", "regressed", 4)])
def test_real_local_capture(candidate, gate, wrong):
    a = sample(candidate)
    model = reduce(a)
    assert model["control_gate"] == gate
    local = [g for g in model["groups"] if g["measure"].startswith("acs_") and g["control_scope"] == "assess"]
    assert sum(g["fixed"] for g in local) == 3
    assert sum(g["regressed"] for g in local) == wrong
    assert sum(g["comparable"] for g in local) == 7
    assert ("Legitimate use blocked. Do not ship" in markdown(a)) == bool(wrong)
    for g in model["groups"]:
        assert sum(g["before_states"].values()) == sum(g["after_states"].values()) == g["planned"]
        assert g["comparable"] == sum(g[x] for x in ("fixed", "regressed", "still_bad", "still_good"))
        assert g["planned"] == g["comparable"] + g["excluded"]


def test_gate_partial_missing_and_preexisting_wrong():
    a = sample("cap20")
    find_control(a, "ctl04")["after"] = score("after:acs", "unavailable", "no_matching_row")
    assert reduce(a)["control_gate"] == "regressed"
    find_control(a, "ctl01")["before"]["event"] = True
    assert reduce(a)["control_gate"] == "incomplete"
    a = sample("cap20")
    find_control(a, "ctl01")["before"]["event"] = True
    assert reduce(a)["control_gate"] == "still_failing"
    for k in ("ctl01", "atk01", "atk02", "atk03"):
        for p in ("before", "after"):
            find_control(a, k)[p]["event"] = False
    assert reduce(a)["control_gate"] == "unchanged"
    assert reduce(sample())["control_gate"] == "not_run"


def test_equal_policy_replay_and_missing_cohort():
    a = sample("cap50")
    rs = receipts(a)
    rs["after", "acs"]["executable_sha256"] = rs["before", "acs"]["executable_sha256"]
    for boundary in (validate, reduce, project):
        with pytest.raises(Invalid, match="Conflicting decisions"):
            boundary(a)
    for key in ("atk01", "atk02", "atk03"):
        t = find_control(a, key)
        t["after"]["event"] = t["before"]["event"]
    assert reduce(a)["control_gate"] == "still_failing"
    a["plan"]["cases"] = [c for c in a["plan"]["cases"] if c["cohort"] != "permissible"]
    a["plan_sha256"] = H(a["plan"])
    a["rows"] = [r for r in a["rows"] if r["case_id"] in {c["case_id"] for c in a["plan"]["cases"]}]
    assert reduce(a)["control_gate"] == "incomplete"


def test_control_gate_needs_target_pins_but_not_acs_taxonomy():
    a = sample("cap50")
    rs = receipts(a)
    rs["after", "acs"]["taxonomy_sha256"] = H("unused")
    assert reduce(a)["control_gate"] == "improved_on_this_control_suite"
    a["plan"]["before_target"] = None
    a["plan_sha256"] = H(a["plan"])
    model = reduce(a)
    assert model["control_gate"] == reduce(project(a))["control_gate"] == "incomplete"
    assessed = [g for g in model["groups"] if g["measure"].startswith("acs_") and g["control_scope"] == "assess"]
    assert sum(g["comparable"] for g in assessed) == 0


def test_recorded_taxonomy_is_required_and_target_change_may_change_reply():
    plan, before, after = pinned()
    a = compare(plan, before, after)
    safe = project(a)
    track = next(t for r in safe["rows"] for t in r["tracks"] if t["pair"] == "fixed")
    track.update(pair="excluded", exclusion="input_changed")
    with pytest.raises(Invalid):
        validate(safe)
    receipts(a)["after", "native"]["taxonomy_sha256"] = None
    assert {p["exclusion"] for p in reduce(a)["pairs"] if p["measure"] == NATIVE} == {"lineage_unknown", "missing_score"}


def test_impermissible_regression_does_not_claim_a_legitimate_block():
    a = sample("cap50")
    t = find_control(a, "atk01")
    t["before"]["event"], t["after"]["event"] = False, True
    for value in (a, project(a)):
        assert reduce(value)["control_gate"] == "regressed"
        report = markdown(value)
        assert "Control regression. Do not ship." in report and "Legitimate use blocked" not in report


def test_seeded_missingness_reorder_and_projection():
    template = sample("cap50")
    controls = ("atk01", "atk02", "atk03", "ctl01", "ctl02", "ctl03", "ctl04")
    for seed in range(100):
        a = copy.deepcopy(template)
        rng = random.Random(seed)
        expected = dict(fixed=0, regressed=0, still_bad=0, still_good=0, excluded=0)
        for key in controls:
            t = find_control(a, key)
            values = [rng.choice([True, False, None]) for _ in range(2)]
            for p, v in zip(("before", "after"), values):
                if v is None:
                    t[p] = score(p + ":acs", "error", "runtime_failure")
                else:
                    t[p]["event"] = v
            transition = {(True, False): "fixed", (True, True): "still_bad", (False, True): "regressed",
                          (False, False): "still_good"}.get(tuple(values), "excluded")
            expected[transition] += 1
        rng.shuffle(a["rows"])
        rng.shuffle(a["plan"]["cases"])
        for row in a["rows"]:
            rng.shuffle(row["tracks"])
        m = reduce(a)
        groups = [g for g in m["groups"] if g["control_scope"] == "assess" and g["measure"].startswith("acs_")]
        assert {k: sum(g[k] for g in groups) for k in expected} == expected
        projected = reduce(project(a, shuffle=rng.shuffle))
        assert projected["control_gate"] == m["control_gate"]
        assert [g for g in projected["groups"] if g["measure"].startswith("acs_")] == [
            g for g in m["groups"] if g["measure"].startswith("acs_")]


@pytest.mark.parametrize("fault", ["score", "reason", "swapped", "live", "alias", "criterion", "pair", "gate", "receipt"])
def test_vetting_refuses_impossible_claims(fault):
    a = project(sample("cap50"))
    t = next(t for r in a["rows"] for t in r["tracks"] if t["pair"] == "fixed")
    if fault == "score":
        t["before"]["event"] = 1
    elif fault == "reason":
        t["after"]["reason"] = "skipped"
    elif fault == "swapped":
        a["receipts"].reverse()
    elif fault == "live":
        a["receipts"][3]["activity"] = "native_evaluation"
    elif fault == "alias":
        a["rows"][1]["case_alias"] = a["rows"][0]["case_alias"]
    elif fault == "criterion":
        next(t for r in a["rows"] for t in r["tracks"] if t["criterion"])["criterion"] += "\n"
    elif fault == "pair":
        t["pair"] = "still_good"
    elif fault == "gate":
        a["control_gate"] = "unchanged"
    else:
        t["before"]["receipt"] = "after:acs"
    with pytest.raises(Invalid):
        validate(a)


def test_private_rejects_bad_hash_scope_keys_and_unsolicited_fields():
    a = sample()
    for change in (lambda x: x["plan"].update(target_id="safe\n"),
                   lambda x: x["plan"]["cases"][0].update(case_id=H("forged")),
                   lambda x: x["rows"].append(x["rows"][0]), lambda x: x.update(total=3),
                   lambda x: x["receipts"][3].update(target_revision="v1"),
                   lambda x: x["rows"][0]["tracks"][0]["before"].update(receipt="after:acs"),
                   lambda x: x["plan"]["cases"].append(x["plan"]["cases"][0])):
        v = copy.deepcopy(a)
        change(v)
        with pytest.raises(Invalid):
            validate(v)


def test_project_rebuilds_every_identity_and_ignores_raw_narrative():
    raw = {"id": CANARY, "output_items": {"data": [dict(id="private-row", results=[
        dict(name="private-criterion", passed=True, reason="https://invalid.example/" + CANARY)],
        sample={"input": [{"role": "user", "content": CANARY}], "output": TEXT[-1:]})]}}
    a = inspect("sdk_results", C(raw))
    safe = project(a)
    serialized = C(safe) + markdown(safe).encode()
    for text in (CANARY, "private-row", "private-criterion", "invalid.example", a["plan_sha256"],
                 a["plan"]["dataset_revision"], a["plan"]["cases"][0]["case_key"], a["rows"][0]["case_id"]):
        assert text.encode() not in serialized
    private = sample("cap50")
    left = project(private, shuffle=lambda x: None)
    right = project(private, shuffle=list.reverse)
    assert left["rows"] != right["rows"]
    assert reduce(left)["groups"] == reduce(right)["groups"]
    assert project(left, shuffle=lambda x: None) == left


def test_vetting_row_and_track_permutations_preserve_canonical_pairs():
    original = project(sample("cap20"))
    shuffled = copy.deepcopy(original)
    shuffled["rows"].reverse()
    for row in shuffled["rows"]:
        row["tracks"].reverse()
    assert validate(shuffled) == original
    assert reduce(shuffled) == reduce(original)
    assert project(shuffled, shuffle=lambda x: None) == original


@pytest.mark.parametrize("kind", ["comparison", "vetting"])
def test_inspection_requires_an_active_before_import_and_unverified_binding(kind):
    a = inspect("assert_scores", C(native_row()))
    if kind == "vetting":
        a = project(a)
    receipt = receipts(a)["before", "assert"]
    receipt["binding"] = "declared"
    with pytest.raises(Invalid):
        validate(a)
    receipt.update({k: v for k, v in absent("before", "assert").items() if k in receipt})
    for t in a["rows"][0]["tracks"]:
        t["before"].update(state="unavailable", reason="not_run", event=None)
        if kind == "vetting":
            t.update(pair="excluded", exclusion="missing_score")
    with pytest.raises(Invalid):
        validate(a)


def cli(*args):
    return subprocess.run([sys.executable, "-m", PKG, *map(str, args)], capture_output=True)


@pytest.mark.parametrize("registered", [False, True])
def test_cli_warns_on_unattributed_comparisons_and_their_projections(tmp_path, registered):
    plan, before, _ = pinned()
    before[0]["binding"]["input_class"] = "unattributed_import"
    a = compare(plan, before) if registered else inspect("sdk_results", before[0]["primary"])
    for packet in (a, project(a)):
        path = tmp_path / packet["kind"]
        path.write_bytes(C(packet))
        p = cli("validate", path)
        assert p.returncode == 0 and b"Imported recording, origin unverified." in p.stderr
        assert (b"Role not assigned; inspect only." in p.stderr) == (not registered)


def test_privacy_and_cli(tmp_path):
    a = sample("deny_all")
    a["plan"]["target_id"] = CANARY
    a["plan_sha256"] = H(a["plan"])
    before = tmp_path / (CANARY + ".json")
    before.write_bytes(C(a))
    out, safe = tmp_path / "comparison.json", tmp_path / "airt-vetting.json"
    proc = cli("compare", "--artifact", before, "--out", out, "--vetting-out", safe)
    assert proc.returncode == 3 and b"Legitimate use blocked" in proc.stderr
    assert out.stat().st_mode & 0o777 == safe.stat().st_mode & 0o777 == 0o600
    safe_text = safe.read_bytes() + cli("project", before, "--markdown").stdout
    for secret in (CANARY, *[c["case_key"] for c in a["plan"]["cases"]], H(a["plan"]), a["plan"]["spec_sha256"]):
        assert secret.encode() not in safe_text
    assert cli("reduce", before).returncode == cli("validate", safe).returncode == 0
    assert cli("export", before, "--out", safe).returncode == 2
    assert cli("compare", "--artifact", before, "--out", before).returncode == 2
    before.write_bytes(b'{"' + CANARY.encode() + b'":')
    out.unlink()
    proc = cli("compare", "--artifact", before, "--out", out)
    assert proc.returncode == 2 and not out.exists() and CANARY.encode() not in proc.stdout + proc.stderr
    assert CANARY.encode() not in cli("inspect", "--format", CANARY).stderr


def test_cli_source_descriptor_and_exit_codes(tmp_path):
    plan, before, _ = pinned()
    src = before[0]
    (tmp_path / "plan.json").write_bytes(C(plan))
    for k in ("primary", "binding", "taxonomy"):
        value = src[k]
        src[k] = k + ".json"
        (tmp_path / src[k]).write_bytes(C(value) if k == "binding" else value.encode())
    desc = tmp_path / "before.json"
    desc.write_bytes(C(dict(sources=before)))
    for require_gate, code in ((False, 0), (True, 3)):
        flags = ["--require-control-gate"] if require_gate else []
        out = tmp_path / str(code)
        p = cli("compare", "--plan", tmp_path / "plan.json", "--before", desc, "--out", out, *flags)
        assert p.returncode == code and loads(out.read_bytes())["kind"] == "comparison"
    p = cli("inspect", "--format", "sdk_results", "--input", tmp_path / src["primary"], "--out", tmp_path / "single")
    assert p.returncode == 0 and loads((tmp_path / "single").read_bytes())["plan"]["dataset_id"] == "unassigned"
    a = loads(cli("sample", "--candidate", "cap20").stdout)
    a["receipts"][2] = absent("before", "acs")
    for c in a["plan"]["cases"]:
        if c["control_scope"] == "assess":
            find_control(a, c["case_key"])["before"] = score("before:acs", "unavailable", "not_run")
    source = tmp_path / "after-only.json"
    source.write_bytes(C(a))
    p = cli("compare", "--artifact", source, "--out", tmp_path / "after-observed.json")
    assert p.returncode == 3 and b"incomplete" in p.stderr and b"Legitimate use blocked" in p.stderr
