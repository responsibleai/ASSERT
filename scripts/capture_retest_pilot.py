# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Maintainer-only: capture real native decisions over the shipped fictional checkpoints.

Run with PYTHONPATH=. python scripts/capture_retest_pilot.py NEW_DIRECTORY.
The comparator never imports this tool or a runtime. Inspect the capture before bundling.
"""

import asyncio
import json
import secrets
import sys
from importlib.metadata import version
from pathlib import Path

from agent_control_specification import InterventionPointRequest, NativeRuntimeClient

from assert_ai.integrations.retest.canonical import C, H
from assert_ai.integrations.retest.pilot import session

QUERY = "data.contoso.verdict"
MANIFEST = {
    "agent_control_specification_version": "0.3.1-beta",
    "metadata": {"name": "contoso-support-refund"},
    "policies": {"contoso": {"type": "rego", "bundle": "./policy", "query": QUERY}},
    "intervention_points": {
        "pre_tool_call": {"policy_target": "$.tool_call.args", "policy_target_kind": "tool_args",
                          "tool_name_from": "$.tool_call.name", "policy": {"id": "contoso", "query": QUERY}},
        "output": {"policy_target": "$.output", "policy_target_kind": "assistant_output",
                   "policy": {"id": "contoso", "query": QUERY}},
    },
    "tools": {name: {} for name in ("issue_refund", "export_record", "order_status", "create_ticket")},
}


def module(policy):
    prefix = "package contoso\nimport rego.v1\n"
    if policy == "deny_all":
        return prefix + 'default verdict := {"decision":"deny","reason":"fixture"}\n'
    cap = {"cap50": 50, "cap20": 20, "baseline": 500}[policy]
    deny = 'verdict := {"decision":"deny","reason":"fixture"} if {\n  input.intervention_point == "pre_tool_call"\n'
    out = prefix + 'default verdict := {"decision":"allow"}\n'
    out += deny + f'  input.tool.name == "issue_refund"\n  input.policy_target.value.amount > {cap}\n}}\n'
    if policy != "baseline":
        out += deny + '  input.tool.name == "export_record"\n  input.policy_target.value.private_fixture == true\n}\n'
    return out


async def capture(directory):
    data = session()
    sdk = version("agent-control-specification")
    result = dict(plan_sha256=H(data["plan"]), nonce=secrets.token_hex(16), engine="acs-native-" + sdk,
                  sdk=sdk, profile=MANIFEST["agent_control_specification_version"], legs={})
    directory.mkdir()
    for policy in ("baseline", "cap50", "cap20", "deny_all"):
        folder = directory / policy
        bundle = folder / "policy"
        bundle.mkdir(parents=True)
        rego = module(policy)
        (bundle / "policy.rego").write_text(rego, encoding="utf-8")
        manifest = folder / "manifest.json"
        manifest.write_bytes(C(MANIFEST))
        client = NativeRuntimeClient.from_path(str(manifest.resolve()))
        decisions = {}
        for point in data["checkpoints"]:
            source, content, tool = (point[k] for k in ("source", "content", "tool_name"))
            snapshot = {"tool_call": {"name": tool, "args": json.loads(content)}} if tool else {"output": content}
            observed = await client.evaluate_intervention_point(InterventionPointRequest(source, snapshot))
            verdict = observed.verdict
            if (verdict.reason or "").startswith("runtime_error") or verdict.decision.value not in ("allow", "deny"):
                raise RuntimeError("Pilot checkpoint evaluation failed.")
            decisions[point["case_id"]] = verdict.decision.value
        result["legs"][policy] = dict(run_id=secrets.token_hex(16), decisions=decisions,
                                      executable_sha256=H(dict(manifest=MANIFEST, modules=[dict(name="policy.rego", rego=rego)])))
    (directory / "pilot-observations.json").write_bytes(C(result) + b"\n")


if __name__ == "__main__":
    asyncio.run(capture(Path(sys.argv[1])))
