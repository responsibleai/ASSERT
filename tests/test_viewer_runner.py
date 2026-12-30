# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import os
import shutil
import subprocess
import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.node_runner import node_supports_ts, node_ts_args


ROOT = Path(__file__).resolve().parents[1]
RUNNER_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "runner.ts"
RUN_SPAWN_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "run-spawn.ts"
RUN_STATUS_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "run-status.ts"
ARTIFACTS_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "artifacts.ts"
CONFIG_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "config.ts"


@unittest.skipUnless(node_supports_ts(), "node binary lacks TypeScript support (need ≥ 22.6)")
class ViewerRunnerTest(unittest.TestCase):
    def _copy_runner_harness(self, harness_dir: Path) -> Path:
        runner_path = harness_dir / "runner.ts"
        run_status_path = harness_dir / "run-status.ts"
        artifacts_path = harness_dir / "artifacts.ts"
        config_path = harness_dir / "config.ts"

        runner_source = RUNNER_SRC.read_text(encoding="utf-8").replace(
            "./run-status.js", "./run-status.ts"
        )
        run_status_source = (
            RUN_STATUS_SRC.read_text(encoding="utf-8")
            .replace("./artifacts.js", "./artifacts.ts")
            .replace("./config.js", "./config.ts")
        )
        artifacts_source = ARTIFACTS_SRC.read_text(encoding="utf-8").replace(
            "./config.js", "./config.ts"
        )

        runner_path.write_text(runner_source, encoding="utf-8")
        run_status_path.write_text(run_status_source, encoding="utf-8")
        artifacts_path.write_text(artifacts_source, encoding="utf-8")
        shutil.copyfile(CONFIG_SRC, config_path)
        return runner_path

    def _run_node(
        self,
        *,
        harness_dir: Path,
        script: str,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["node", *node_ts_args(), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            cwd=harness_dir,
            env=env,
            check=False,
            timeout=20,
        )

    def test_runner_exit_before_manifest_has_a_terminal_status(self) -> None:
        """Observe the detached runner through the same status loader as the monitor."""
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            root = Path(tmp_dir)
            runner_path = self._copy_runner_harness(root)
            spawn_path = root / "run-spawn.ts"
            spawn_path.write_text(
                RUN_SPAWN_SRC.read_text(encoding="utf-8")
                .replace("./artifacts.js", "./artifacts.ts")
                .replace("./config.js", "./config.ts"),
                encoding="utf-8",
            )
            (root / "fixture.mjs").write_text(
                textwrap.dedent(
                    """\
                    import fs from 'node:fs';
                    import path from 'node:path';
                    const runDir = path.dirname(process.argv.at(-1));
                    const run = path.basename(runDir);
                    if (run === 'manifest-written') {
                      fs.writeFileSync(
                        path.join(runDir, 'manifest.json'),
                        JSON.stringify({ status: 'completed' }),
                      );
                      process.exitCode = 17;
                    } else if (run === 'signal-exit') {
                      process.kill(process.pid, 'SIGTERM');
                    } else {
                      process.exitCode = run === 'error-exit' ? 17 : 0;
                    }
                    """
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "ARTIFACTS_ROOT": str(root / "results"),
                "MEASUREMENTS_ROOT": str(root),
                "ASSERT_AI_COMMAND": "node fixture.mjs",
            }
            script = textwrap.dedent(
                f"""\
                import assert from 'node:assert/strict';
                import fs from 'node:fs';
                import path from 'node:path';
                import {{ setTimeout as delay }} from 'node:timers/promises';
                const {{ loadRunStatusPayload, getActiveRuns }} = await import({json.dumps(runner_path.as_uri())});
                const {{ spawnAssertAiRun, writeRunConfigFiles }} = await import({json.dumps(spawn_path.as_uri())});
                const suite = 'suite-a';
                const cases = [['error-exit', 17, undefined], ['zero-exit', 0, undefined]];
                if (process.platform !== 'win32') cases.push(['signal-exit', null, 'SIGTERM']);
                for (const [run, exitCode, expectedSignal] of cases) {{
                  const written = writeRunConfigFiles({{
                    suite, run, behaviorName: 'accuracy', configObject: {{}},
                    warnings: [], extraFiles: []
                  }});
                  assert.equal(loadRunStatusPayload(suite, run), null);
                  assert.ok((await spawnAssertAiRun(written)).pid > 0);
                  let state = loadRunStatusPayload(suite, run);
                  const deadline = Date.now() + 5000;
                  while (!state && Date.now() < deadline) {{
                    await delay(10);
                    state = loadRunStatusPayload(suite, run);
                  }}
                  assert.equal(state?.status, 'failed', run);
                  assert.equal(state.startupFailed, true);
                  assert.equal(state.exitCode, exitCode);
                  assert.equal(state.signal, expectedSignal);
                  const manifestPath = path.join(written.runDir, 'manifest.json');
                  assert.ok(!fs.existsSync(manifestPath));
                  assert.deepEqual(getActiveRuns(), []);
                  fs.writeFileSync(manifestPath, JSON.stringify({{ status: 'completed' }}));
                  const completed = loadRunStatusPayload(suite, run);
                  assert.equal(completed?.status, 'completed');
                  assert.equal(completed.startupFailed, undefined);
                }}

                const manifestRun = 'manifest-written';
                const manifestWritten = writeRunConfigFiles({{
                  suite, run: manifestRun, behaviorName: 'accuracy', configObject: {{}},
                  warnings: [], extraFiles: []
                }});
                const spawned = await spawnAssertAiRun(manifestWritten);
                assert.ok(spawned.pid > 0);
                const exitDeadline = Date.now() + 5000;
                let exited = false;
                while (Date.now() < exitDeadline) {{
                  try {{
                    process.kill(spawned.pid, 0);
                  }} catch (error) {{
                    if (error && typeof error === 'object' && 'code' in error && error.code === 'ESRCH') {{
                      exited = true;
                      break;
                    }}
                    throw error;
                  }}
                  await delay(10);
                }}
                assert.equal(exited, true, 'manifest-written child should exit before deadline');
                await delay(100);
                const manifestState = loadRunStatusPayload(suite, manifestRun);
                assert.equal(manifestState?.status, 'completed');
                assert.equal(manifestState.startupFailed, undefined);
                const failurePath = path.join(manifestWritten.runDir, 'viewer_startup_failure.json');
                assert.ok(!fs.existsSync(failurePath));
                assert.ok(!fs.existsSync(`${{failurePath}}.tmp`));

                assert.equal(loadRunStatusPayload(suite, 'unknown-run'), null);
                """
            )
            result = self._run_node(harness_dir=root, script=script, env=env)
            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")

    def test_load_run_status_payload_handles_startup_failure_signal_and_malformed_receipts(self) -> None:
        """Validate optional signal exposure and fail-closed parsing for startup failure receipts."""
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            tmp_root = Path(tmp_dir)
            harness_dir = tmp_root / "harness"
            harness_dir.mkdir()
            runner_path = self._copy_runner_harness(harness_dir)

            artifacts_root = tmp_root / "artifacts" / "results"
            live_dir = artifacts_root / "suite-live" / "run-live"
            live_dir.mkdir(parents=True, exist_ok=True)
            (live_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "status": "running",
                        "started_at": "2026-03-31T00:00:00Z",
                        "stages": {"inference": "running"},
                    }
                ),
                encoding="utf-8",
            )

            valid_cases = [
                ("signal-term", '{"exitCode":null,"signal":"SIGTERM"}'),
                ("signal-null", '{"exitCode":1,"signal":null}'),
                ("signal-omitted", '{"exitCode":2}'),
            ]
            for run_id, raw in valid_cases:
                run_dir = artifacts_root / "suite-valid" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "viewer_startup_failure.json").write_text(raw, encoding="utf-8")

            invalid_cases = [
                ("truncated-json", "{"),
                ("null-payload", "null"),
                ("string-exit-code", '{"exitCode":"1"}'),
                ("float-exit-code", '{"exitCode":1.5}'),
                ("numeric-signal", '{"exitCode":null,"signal":123}'),
                ("empty-signal", '{"exitCode":null,"signal":""}'),
            ]
            for run_id, raw in invalid_cases:
                run_dir = artifacts_root / "suite-invalid" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "viewer_startup_failure.json").write_text(raw, encoding="utf-8")

            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACTS_ROOT": str(artifacts_root),
                    "MEASUREMENTS_ROOT": str(ROOT),
                }
            )
            script = textwrap.dedent(
                f"""\
                import assert from 'node:assert/strict';
                const {{ loadRunStatusPayload, getActiveRuns }} = await import({json.dumps(runner_path.as_uri())});

                const signalTerm = loadRunStatusPayload('suite-valid', 'signal-term');
                assert.equal(signalTerm?.status, 'failed');
                assert.equal(signalTerm.startupFailed, true);
                assert.equal(signalTerm.exitCode, null);
                assert.equal(signalTerm.signal, 'SIGTERM');

                const signalNull = loadRunStatusPayload('suite-valid', 'signal-null');
                assert.equal(signalNull?.status, 'failed');
                assert.equal(signalNull.startupFailed, true);
                assert.equal(signalNull.exitCode, 1);
                assert.equal(signalNull.signal, null);

                const signalOmitted = loadRunStatusPayload('suite-valid', 'signal-omitted');
                assert.equal(signalOmitted?.status, 'failed');
                assert.equal(signalOmitted.startupFailed, true);
                assert.equal(signalOmitted.exitCode, 2);
                assert.equal(signalOmitted.signal, undefined);

                for (const runId of {json.dumps([run_id for run_id, _ in invalid_cases])}) {{
                  assert.throws(
                    () => loadRunStatusPayload('suite-invalid', runId),
                    (error) => error instanceof Error && error.name === 'ArtifactParseError',
                    runId,
                  );
                }}

                const active = getActiveRuns();
                assert.equal(active.length, 1);
                assert.equal(active[0].suiteId, 'suite-live');
                assert.equal(active[0].runId, 'run-live');
                """
            )
            result = self._run_node(harness_dir=harness_dir, script=script, env=env)
            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")

    def test_load_persisted_run_state_reads_minimal_manifest(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            tmp_root = Path(tmp_dir)
            harness_dir = tmp_root / "harness"
            harness_dir.mkdir()
            runner_path = self._copy_runner_harness(harness_dir)

            artifacts_root = tmp_root / "artifacts" / "results"
            run_dir = artifacts_root / "suite-trace" / "run-trace"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "started_at": 1774565712.0,
                        "stages": {
                            "inference": "failed",
                            "judge": "completed",
                        },
                    }
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACTS_ROOT": str(artifacts_root),
                    "MEASUREMENTS_ROOT": str(ROOT),
                }
            )
            script = textwrap.dedent(
                f"""\
                const {{ loadPersistedRunState }} = await import({json.dumps(runner_path.as_uri())});
                const state = loadPersistedRunState('suite-trace', 'run-trace');
                console.log(JSON.stringify(state));
                """
            )
            result = self._run_node(harness_dir=harness_dir, script=script, env=env)

            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["exitCode"], 1)
            self.assertIsNone(payload["currentStage"])
            self.assertEqual(payload["stages"], {"inference": "error", "judge": "completed"})
    def test_get_active_runs_lists_only_running_manifests(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            tmp_root = Path(tmp_dir)
            harness_dir = tmp_root / "harness"
            harness_dir.mkdir()
            runner_path = self._copy_runner_harness(harness_dir)

            artifacts_root = tmp_root / "artifacts" / "results"
            running_dir = artifacts_root / "suite-a" / "run-live"
            completed_dir = artifacts_root / "suite-b" / "run-done"
            running_dir.mkdir(parents=True, exist_ok=True)
            completed_dir.mkdir(parents=True, exist_ok=True)

            (running_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "status": "running",
                        "started_at": "2026-03-31T00:00:00Z",
                        "stages": {"inference": "running", "judge": "pending"},
                    }
                ),
                encoding="utf-8",
            )
            (completed_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "started_at": "2026-03-30T23:00:00Z",
                        "stages": {"inference": "completed", "judge": "completed"},
                    }
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACTS_ROOT": str(artifacts_root),
                    "MEASUREMENTS_ROOT": str(ROOT),
                }
            )
            script = textwrap.dedent(
                f"""\
                const {{ getActiveRuns }} = await import({json.dumps(runner_path.as_uri())});
                const runs = getActiveRuns();
                console.log(JSON.stringify(runs));
                """
            )
            result = self._run_node(harness_dir=harness_dir, script=script, env=env)

            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
            payload = json.loads(result.stdout)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["suiteId"], "suite-a")
            self.assertEqual(payload[0]["runId"], "run-live")
            self.assertEqual(payload[0]["status"], "running")
            self.assertEqual(payload[0]["currentStage"], "inference")

    def test_load_run_status_payload_rejects_unsafe_ids(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            tmp_root = Path(tmp_dir)
            harness_dir = tmp_root / "harness"
            harness_dir.mkdir()
            runner_path = self._copy_runner_harness(harness_dir)

            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACTS_ROOT": str(tmp_root / "artifacts" / "results"),
                    "MEASUREMENTS_ROOT": str(ROOT),
                }
            )
            script = textwrap.dedent(
                f"""\
                const {{ loadRunStatusPayload }} = await import({json.dumps(runner_path.as_uri())});
                console.log(JSON.stringify({{ payload: loadRunStatusPayload('../suite-a', 'run-a') }}));
                """
            )
            result = self._run_node(harness_dir=harness_dir, script=script, env=env)

            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
            payload = json.loads(result.stdout)
            self.assertIsNone(payload["payload"])

    def test_load_persisted_run_state_surfaces_invalid_manifest_json(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            tmp_root = Path(tmp_dir)
            harness_dir = tmp_root / "harness"
            harness_dir.mkdir()
            runner_path = self._copy_runner_harness(harness_dir)

            artifacts_root = tmp_root / "artifacts" / "results"
            run_dir = artifacts_root / "suite-a" / "run-a"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "manifest.json").write_text("{invalid json", encoding="utf-8")

            env = os.environ.copy()
            env.update(
                {
                    "ARTIFACTS_ROOT": str(artifacts_root),
                    "MEASUREMENTS_ROOT": str(ROOT),
                }
            )
            script = textwrap.dedent(
                f"""\
                try {{
                  const {{ loadPersistedRunState }} = await import({json.dumps(runner_path.as_uri())});
                  loadPersistedRunState('suite-a', 'run-a');
                  console.log(JSON.stringify({{ ok: true }}));
                }} catch (error) {{
                  console.log(JSON.stringify({{
                    ok: false,
                    name: error.name,
                    message: error.message
                  }}));
                }}
                """
            )
            result = self._run_node(harness_dir=harness_dir, script=script, env=env)

            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
            payload = json.loads(result.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["name"], "ArtifactParseError")
            self.assertIn("manifest.json", payload["message"])


if __name__ == "__main__":
    unittest.main()
