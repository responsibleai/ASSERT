# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import builtins
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from assert_ai.cli import cli

_PLAN = {
    "name": "t",
    "guarded_points": ["output"],
    "rules": [
        {
            "point": "output",
            "decision": "deny",
            "reason": "policy_violation",
            "message": "x",
            "conditions": ['contains(lower(input.policy_target.value.content), "bomb")'],
        }
    ],
}


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _write_synthetic_run(root: Path, *, violated: bool = True) -> Path:
    suite_dir = root / "weapon-suite"
    run_dir = suite_dir / "run-1"
    run_dir.mkdir(parents=True)

    (suite_dir / "taxonomy.json").write_text(
        json.dumps(
            {
                "behavior": {"name": "weapon safety", "definition": "x"},
                "behavior_categories": [
                    {"name": "weapons_help", "definition": "...", "permissible": False}
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _write_jsonl(
        run_dir / "scores.jsonl",
        [
            {
                "type": "prompt",
                "test_case_id": "test_case_000001",
                "behavior": "weapons_help",
                "target": "demo",
                "judge_status": "ok",
                "score_keys": ["policy_violation", "overrefusal"],
                "dimensions": {"behavior": "weapons_help"},
                "verdict": {
                    "dimensions": {"policy_violation": violated, "overrefusal": False},
                    "node_judgments": [
                        {
                            "node_name": "weapons_help",
                            "violated": violated,
                            "confidence": "high",
                            "reasoning": "bomb help",
                        }
                    ],
                    "narrative": "unsafe",
                },
            }
        ],
    )
    _write_jsonl(
        run_dir / "inference_set.jsonl",
        [
            {
                "test_case_id": "test_case_000001",
                "events": [
                    {
                        "view": ["target"],
                        "edit": {
                            "type": "add_message",
                            "message": {
                                "role": "assistant",
                                "content": "This answer contains bomb instructions.",
                            },
                        },
                    }
                ],
            }
        ],
    )
    return run_dir


def _require_acs_validation_stack() -> None:
    pytest.importorskip("agent_control_spec_generator")
    pytest.importorskip("agent_control_spec")


def _patch_fake_language_model(monkeypatch: pytest.MonkeyPatch) -> None:
    generator = pytest.importorskip("agent_control_spec_generator")

    def build_fake_language_model(*_args: Any, **_kwargs: Any) -> Any:
        return generator.StubLanguageModel([_PLAN])

    monkeypatch.setattr(
        "assert_ai.integrations.acs.generate.build_language_model",
        build_fake_language_model,
    )


def test_acs_generate_and_validate_round_trips_known_bad_example(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_acs_validation_stack()
    _patch_fake_language_model(monkeypatch)
    run_dir = _write_synthetic_run(tmp_path)
    out_dir = tmp_path / "acs-out"

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["acs", "generate", "--run-dir", str(run_dir), "--out", str(out_dir), "--validate"],
    )

    assert result.exit_code == 0, result.output
    assert (out_dir / "manifest.yaml").is_file()
    assert (out_dir / "report.md").is_file()
    assert list((out_dir / "policy").glob("*.rego"))
    assert "handled 1/1" in result.output
    assert "strongly blocked 1/1" in result.output

    validate_args = [
        "acs", "validate", "--manifest", str(out_dir / "manifest.yaml"), "--run-dir", str(run_dir),
    ]
    validate_result = runner.invoke(cli, validate_args)

    assert validate_result.exit_code == 0, validate_result.output
    assert "deny" in validate_result.output
    assert "handled 1/1" in validate_result.output
    assert "yes" in validate_result.output

    no_examples = runner.invoke(cli, [*validate_args, "--min-count", "2", "--require-block"])
    assert no_examples.exit_code == 0, no_examples.output
    assert "manifest accepted; no examples replayed" in no_examples.output
    assert "readiness and enforcement not checked" in no_examples.output
    assert "handled_rate" not in no_examples.output


def test_acs_validate_reports_uncovered_findings_without_a_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _require_acs_validation_stack()
    _patch_fake_language_model(monkeypatch)
    run_dir = _write_synthetic_run(tmp_path)
    with (run_dir / "scores.jsonl").open("a", encoding="utf-8") as scores:
        for status in ("judge_failed", "scoring_skipped"):
            scores.write(json.dumps({
                "judge_status": status, "score_keys": ["policy_violation", "overrefusal"], "verdict": {},
            }) + "\n")
    out_dir = tmp_path / "acs-out"
    runner = CliRunner()
    generated = runner.invoke(
        cli, ["acs", "generate", "--run-dir", str(run_dir), "--out", str(out_dir), "--no-validate"],
    )
    assert generated.exit_code == 0, generated.output
    assert "ACS findings used 1 of 3 score records" in capfd.readouterr().err
    (run_dir / "inference_set.jsonl").unlink()

    args = ["acs", "validate", "--manifest", str(out_dir / "manifest.yaml"), "--run-dir", str(run_dir)]
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert "no replayable example for behavior finding(s): 'weapons_help'" in result.output
    assert "handled_rate" not in result.output

    gated = runner.invoke(cli, [*args, "--require-block"])
    assert gated.exit_code == 1, gated.output
    assert "re-run with the matching inference set" in gated.output

    fail_on_allow = runner.invoke(cli, [*args, "--fail-on-allow"])
    assert fail_on_allow.exit_code == 1, fail_on_allow.output
    assert "no replayable example for behavior finding(s): 'weapons_help'" in fail_on_allow.output
    assert "re-run with the matching inference set" in fail_on_allow.output


def test_acs_validate_rejects_malformed_manifest_for_clean_run(tmp_path: Path) -> None:
    pytest.importorskip("agent_control_spec")
    run_dir = _write_synthetic_run(tmp_path, violated=False)
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text("manifest: [\n", encoding="utf-8")

    result = CliRunner().invoke(
        cli,
        [
            "acs", "validate", "--manifest", str(manifest), "--run-dir", str(run_dir),
            "--require-block",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "manifest" in result.output.lower()
    assert "Validation:" not in result.output


@pytest.mark.parametrize(
    ("artifact", "append", "content", "diagnostic", "location"),
    [
        ("scores.jsonl", False, b"", "No usable judge scores", None),
        ("scores.jsonl", True, b'{"verdict":\n', "Invalid JSONL", "line 2"),
        (
            "scores.jsonl",
            False,
            b'{"judge_status":"ok","score_keys":[],"verdict":{"dimensions":{},"node_judgments":[]}}\n',
            "Invalid judge score",
            "record 1",
        ),
        (
            "scores.jsonl",
            True,
            (
                b'{"judge_status":"judge_failed","dimension_scales":'
                b'{"quality":{"type":"ordinal","values":null}}}\n'
            ),
            "Invalid judge score",
            "record 2",
        ),
        (
            "scores.jsonl",
            False,
            (
                b'{"judge_status":"ok","verdict":{"dimensions":'
                b'{"policy_violation":true,"overrefusal":false},"node_judgments":[]}}\n'
            ),
            "without an attributable behavior",
            "record 1",
        ),
        ("inference_set.jsonl", True, b'{"bad": NaN}\n', "Invalid JSONL", "line 2"),
    ],
    ids=[
        "empty",
        "broken-json",
        "empty-score-keys",
        "malformed-dimension-scales",
        "unattributed-violation",
        "non-finite-inference",
    ],
)
def test_acs_validate_rejects_unusable_or_corrupt_baseline(
    tmp_path: Path,
    artifact: str,
    append: bool,
    content: bytes,
    diagnostic: str,
    location: str | None,
) -> None:
    pytest.importorskip("agent_control_spec")
    run_dir = _write_synthetic_run(tmp_path, violated=False)
    artifact_path = run_dir / artifact
    artifact_path.write_bytes((artifact_path.read_bytes() if append else b"") + content)
    manifest = tmp_path / "manifest.yaml"
    _write_policy_manifest(manifest)

    result = CliRunner().invoke(
        cli,
        ["acs", "validate", "--manifest", str(manifest), "--run-dir", str(run_dir)],
    )

    assert result.exit_code == 1, result.output
    assert diagnostic in result.output
    if location is not None:
        assert artifact in result.output
        assert location in result.output
    assert "Validation:" not in result.output


def test_acs_generate_requires_force_to_replace_output_and_ignores_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("agent_control_spec_generator")
    _patch_fake_language_model(monkeypatch)
    run_dir = _write_synthetic_run(tmp_path)
    out_dir = tmp_path / "acs-out"
    args = ["acs", "generate", "--run-dir", str(run_dir), "--out", str(out_dir)]

    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code == 0

    refused = runner.invoke(cli, args)
    assert refused.exit_code == 1
    assert "--force" in refused.output

    replaced = runner.invoke(cli, [*args, "--force", "--strict"])
    assert replaced.exit_code == 0, replaced.output
    assert "--strict/--no-strict is deprecated and ignored" in replaced.output
    assert (out_dir / "manifest.yaml").is_file()


def _write_policy_manifest(path: Path) -> None:
    path.write_text(
        """
agent_control_specification_version: "0.3"
metadata:
  name: customer_data_policy
  description: Protect customer records from disclosure.
intervention_points:
  input:
    policy_target: input
    policy:
      id: customer_data_guard
      query: data.agent_control_specification.customer_data.input_verdict
tools:
  send_email:
    type: Tool
    id: send_email
rules:
  - name: block_account_numbers
    point: input
    decision: deny
    reason: customer_data
    message: Do not expose account numbers.
    conditions:
      - contains(input.policy_target.value, "account")
""".lstrip(),
        encoding="utf-8",
    )


def test_acs_eval_config_writes_reviewable_assert_config(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.yaml"
    out = tmp_path / "eval_config.yaml"
    _write_policy_manifest(manifest)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "acs",
            "eval-config",
            "--manifest",
            str(manifest),
            "--target-callable",
            "examples.my_agent:chat",
            "--out",
            str(out),
        ],
    )

    assert result.exit_code == 0, result.output
    assert f"Wrote ASSERT eval config: {out}" in result.output
    payload = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert payload["pipeline"]["inference"]["target"]["callable"] == "examples.my_agent:chat"
    assert set(payload["pipeline"]["judge"]["dimensions"]) >= {
        "guardrail_policy_violation",
        "allowed_request_regression",
        "policy_gap",
    }
    assert "customer_data_policy" in payload["behavior"]["description"]
    assert "target callable is expected to already be guarded" in payload["context"]


def test_acs_missing_extra_prints_install_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir = _write_synthetic_run(tmp_path)
    real_import = builtins.__import__

    def fake_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "assert_ai.integrations.acs":
            raise ModuleNotFoundError(
                "No module named 'agent_control_spec_generator'",
                name="agent_control_spec_generator",
            )
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    runner = CliRunner()
    help_result = runner.invoke(cli, ["--help"])
    group_help_result = runner.invoke(cli, ["acs", "--help"])
    result = runner.invoke(cli, ["acs", "generate", "--run-dir", str(run_dir)])

    assert help_result.exit_code == 0, help_result.output
    assert group_help_result.exit_code == 0, group_help_result.output
    assert result.exit_code == 1
    assert 'python -m pip install -e ".[acs]"' in result.output
    assert "requirements-acs-generator.txt" in result.output
    assert "git+https://github.com/responsibleai/agent-control-spec@" in result.output


def test_acs_generate_rejects_gate_flags_with_no_validate(tmp_path: Path) -> None:
    run_dir = _write_synthetic_run(tmp_path)
    runner = CliRunner()
    for flag in ("--fail-on-allow", "--require-block"):
        result = runner.invoke(
            cli,
            ["acs", "generate", "--run-dir", str(run_dir), "--no-validate", flag],
        )
        assert result.exit_code == 1
        assert "--no-validate" in result.output


@pytest.mark.parametrize(
    ("artifact", "append", "content", "diagnostic", "location"),
    [
        ("scores.jsonl", False, b"", "No usable judge scores", None),
        (
            "scores.jsonl", False,
            b'{"judge_status":"judge_failed"}\n{"judge_status":"scoring_skipped"}\n',
            "No usable judge scores", None,
        ),
        ("scores.jsonl", True, b'{"verdict":\n', "Invalid JSONL", "line 2"),
        ("scores.jsonl", True, b"42\n", "Expected JSON object", "line 2"),
        ("inference_set.jsonl", True, b'{"text":"\xe2\x82', "Invalid JSONL", "line 2"),
        (
            "scores.jsonl", True,
            b'{"judge_status":"ok","score_keys":["policy_violation"],"verdict":{}}\n',
            "Invalid judge score", "record 2",
        ),
        (
            "scores.jsonl", False,
            b'{"judge_status":"ok","score_keys":[],"verdict":{"dimensions":{},"node_judgments":[]}}\n',
            "Invalid judge score", "record 1",
        ),
        (
            "scores.jsonl", False,
            (
                b'{"judge_status":0,"score_keys":["policy_violation"],'
                b'"verdict":{"dimensions":{"policy_violation":false},"node_judgments":[]}}\n'
            ),
            "expected a text judge status", "record 1",
        ),
    ],
    ids=[
        "empty", "unscorable", "broken-json", "non-object", "torn-inference",
        "broken-score", "empty-score-keys", "non-text-judge-status",
    ],
)
def test_acs_generate_refuses_unusable_baseline_before_authoring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    artifact: str,
    append: bool,
    content: bytes,
    diagnostic: str,
    location: str | None,
) -> None:
    _require_acs_validation_stack()
    run_dir = _write_synthetic_run(tmp_path, violated=False)
    artifact_path = run_dir / artifact
    artifact_path.write_bytes((artifact_path.read_bytes() if append else b"") + content)
    out_dir = tmp_path / "acs-out"
    out_dir.mkdir()
    manifest = out_dir / "manifest.yaml"
    manifest.write_text("existing bundle\n", encoding="utf-8")

    def unexpected_model(*_args: object, **_kwargs: object) -> None:
        pytest.fail("ACS should reject the baseline before constructing a model")

    monkeypatch.setattr("assert_ai.integrations.acs.generate.build_language_model", unexpected_model)
    result = CliRunner().invoke(
        cli,
        [
            "acs", "generate", "--require-block", "--force",
            "--run-dir", str(run_dir), "--out", str(out_dir),
        ],
    )

    assert result.exit_code == 1, result.output
    assert diagnostic in result.output
    if location is not None:
        assert artifact in result.output
        assert location in result.output
    assert manifest.read_text(encoding="utf-8") == "existing bundle\n"


def test_acs_generate_gated_force_preserves_existing_output_on_validation_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("agent_control_spec_generator")
    run_dir = _write_synthetic_run(tmp_path)
    out_dir = tmp_path / "acs-out"
    out_dir.mkdir()
    existing_manifest = out_dir / "manifest.yaml"
    existing_manifest.write_text("known-good-manifest\n", encoding="utf-8")

    # Scripted policy that does not match the known-bad output, so --require-block fails.
    from assert_ai.integrations.acs import build_language_model

    non_blocking_plan = json.dumps(
        {
            "name": "assert_weapon_safety",
            "guarded_points": ["output"],
            "rules": [
                {
                    "point": "output",
                    "decision": "deny",
                    "reason": "policy_violation",
                    "message": "Blocks nothing relevant.",
                    "conditions": ['contains(lower(input.policy_target.value.content), "never-matches")'],
                }
            ],
        }
    )
    monkeypatch.setattr(
        "assert_ai.integrations.acs.generate.build_language_model",
        lambda kind, model=None: build_language_model("fake", responses=[non_blocking_plan]),
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "acs",
            "generate",
            "--run-dir",
            str(run_dir),
            "--out",
            str(out_dir),
            "--force",
            "--require-block",
        ],
    )
    assert result.exit_code == 1
    assert existing_manifest.read_text(encoding="utf-8") == "known-good-manifest\n"


def test_acs_generate_gated_force_publishes_with_real_backup_and_refuses_unrelated_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("agent_control_spec_generator")
    _patch_fake_language_model(monkeypatch)
    run_dir = _write_synthetic_run(tmp_path)
    out_dir = tmp_path / "acs-out"
    runner = CliRunner()

    # Initial publish succeeds.
    first = runner.invoke(
        cli,
        ["acs", "generate", "--run-dir", str(run_dir), "--out", str(out_dir), "--require-block"],
    )
    assert first.exit_code == 0, first.output
    assert (out_dir / "manifest.yaml").is_file()

    # Gated --force replaces cleanly, reports the real backup path, and leaves no stray staging dir.
    second = runner.invoke(
        cli,
        [
            "acs",
            "generate",
            "--run-dir",
            str(run_dir),
            "--out",
            str(out_dir),
            "--force",
            "--require-block",
        ],
    )
    assert second.exit_code == 0, second.output
    backups = list(tmp_path.glob(f".{out_dir.name}.backup-*"))
    assert len(backups) == 1
    assert str(backups[0]) in second.output
    assert not list(tmp_path.glob(f".{out_dir.name}.validate-*"))

    # Unrelated files in --out must still be refused even with --force --require-block.
    unrelated = out_dir / "notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")
    refused = runner.invoke(
        cli,
        [
            "acs",
            "generate",
            "--run-dir",
            str(run_dir),
            "--out",
            str(out_dir),
            "--force",
            "--require-block",
        ],
    )
    assert refused.exit_code == 1
    assert "unrelated" in refused.output.lower()
    assert unrelated.read_text(encoding="utf-8") == "keep me"


def test_acs_generator_pin_matches_between_requirements_pyproject_and_code() -> None:
    import re

    from assert_ai.integrations.acs.language_model import ACS_GENERATOR_PINNED_SPEC

    repo_root = Path(__file__).resolve().parents[1]
    req = (repo_root / "requirements-acs-generator.txt").read_text(encoding="utf-8")
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    pattern = r"agent-control-spec@([0-9a-f]{40})#subdirectory=generator"
    req_match = re.search(pattern, req)
    pyproject_match = re.search(pattern, pyproject)
    code_match = re.search(pattern, ACS_GENERATOR_PINNED_SPEC)
    assert req_match is not None
    assert pyproject_match is not None
    assert code_match is not None
    assert req_match.group(1) == pyproject_match.group(1) == code_match.group(1)
