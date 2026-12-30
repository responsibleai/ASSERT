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
RUN_SPAWN_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "run-spawn.ts"
ARTIFACTS_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "artifacts.ts"
CONFIG_SRC = ROOT / "viewer" / "src" / "lib" / "server" / "config.ts"
BEHAVIORS_ROUTE_SRC = ROOT / "viewer" / "src" / "routes" / "api" / "behaviors" / "+server.ts"
SUITE_CONFIG_ROUTE_SRC = (
    ROOT / "viewer" / "src" / "routes" / "api" / "suites" / "[suite_id]" / "config" / "+server.ts"
)


@unittest.skipUnless(node_supports_ts(), "node binary lacks TypeScript support (need >= 22.6)")
class ViewerRunSpawnTest(unittest.TestCase):
    def test_new_suite_uses_selected_saved_behavior_definition(self) -> None:
        """Use the saved definition for new categories, or reject an unavailable selection."""
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            root = Path(tmp_dir)
            for source in (RUN_SPAWN_SRC, ARTIFACTS_SRC, CONFIG_SRC):
                (root / source.name).write_text(
                    source.read_text(encoding="utf-8")
                    .replace("./artifacts.js", "./artifacts.ts")
                    .replace("./config.js", "./config.ts"),
                    encoding="utf-8",
                )
            artifacts_root = root / "results"
            definition = "Answer from the notes only.\nIf absent, say you cannot tell.\n"
            saved_behavior = {"name": "accuracy", "definition": definition}
            for suite_id, taxonomy in (
                ("saved-suite", json.dumps({"behavior": saved_behavior})),
                ("legacy-suite", json.dumps({"risk": saved_behavior})),
                ("display-suite", json.dumps({"behavior": {"name": "Answer Accuracy", "definition": definition}})),
                ("underscore-suite", json.dumps({"behavior": {"name": "Answer_Accuracy", "definition": definition}})),
                ("weapon-suite", json.dumps({"behavior": {"name": "weapon safety", "definition": definition}})),
                ("changed-suite", json.dumps({"behavior": {**saved_behavior, "name": "different"}})),
                ("blank-suite", json.dumps({"behavior": {**saved_behavior, "definition": " "}})),
                ("damaged-suite", "{"),
            ):
                suite_dir = artifacts_root / suite_id
                suite_dir.mkdir(parents=True)
                (suite_dir / "taxonomy.json").write_text(taxonomy, encoding="utf-8")

            # Real taxonomies outside artifacts_root and inside a nested path must still be rejected.
            outside_suite = root / "outside-suite"
            outside_suite.mkdir(parents=True)
            (outside_suite / "taxonomy.json").write_text(
                json.dumps({"behavior": saved_behavior}), encoding="utf-8"
            )
            nested_suite = artifacts_root / "saved-suite" / "nested"
            nested_suite.mkdir(parents=True)
            (nested_suite / "taxonomy.json").write_text(
                json.dumps({"behavior": saved_behavior}), encoding="utf-8"
            )
            # Non-directory suite entry (ENOTDIR on POSIX) and directory taxonomy (EISDIR).
            (artifacts_root / "notes.txt").write_text("not a suite dir", encoding="utf-8")
            (artifacts_root / "dir-taxonomy" / "taxonomy.json").mkdir(parents=True)

            env = {**os.environ, "ARTIFACTS_ROOT": str(artifacts_root)}
            script = textwrap.dedent(
                f"""\
                import assert from 'node:assert/strict';
                const {{ normalizeWizardPayload, WizardValidationError }} =
                  await import({json.dumps((root / RUN_SPAWN_SRC.name).as_uri())});
                const payload = (suiteId, name = 'accuracy', overrides = {{}}) => ({{
                  behavior: {{ mode: 'existing', name, suiteId }},
                  source: 'new', suiteId: 'new-suite', runId: 'v1', evaluationTarget: 'model',
                  applicationContext: 'An assistant with reference notes.',
                  systematize: {{ config: {{ model: 'local/model' }} }},
                  inferencePipeline: {{
                    promptEval: true, config: {{ targetModel: 'local/model', judgeModel: 'local/judge' }}
                  }},
                  ...overrides
                }});

                for (const suiteId of ['saved-suite', 'legacy-suite']) {{
                  assert.deepEqual(normalizeWizardPayload(payload(suiteId)).configObject.behavior,
                    {{ name: 'accuracy', description: {json.dumps(definition)} }});
                }}
                for (const [suiteId, requestedName, expectedSlug] of [
                  ['display-suite', 'answer_accuracy', 'answer_accuracy'],
                  ['underscore-suite', 'answer_accuracy', 'answer_accuracy'],
                  ['weapon-suite', 'weapon_safety', 'weapon_safety'],
                ]) {{
                  assert.deepEqual(
                    normalizeWizardPayload(payload(suiteId, requestedName)).configObject.behavior,
                    {{ name: expectedSlug, description: {json.dumps(definition)} }}
                  );
                }}
                assert.throws(
                  () => normalizeWizardPayload(payload('display-suite', 'different')),
                  error => error instanceof WizardValidationError && /saved behavior/i.test(error.message)
                );
                for (const suiteId of [
                  undefined,
                  'changed-suite',
                  'blank-suite',
                  'damaged-suite',
                  'missing-suite',
                  '../outside-suite',
                  'saved-suite/nested',
                  'notes.txt',
                  'dir-taxonomy',
                ]) {{
                  assert.throws(
                    () => normalizeWizardPayload(payload(suiteId)),
                    error => error instanceof WizardValidationError && /saved behavior/i.test(error.message)
                  );
                }}

                const existingRerun = normalizeWizardPayload(
                  payload('missing-suite', 'accuracy', {{
                    source: 'existing',
                    existingSuiteId: 'missing-suite',
                    suiteId: 'missing-suite',
                  }})
                );
                assert.equal(existingRerun.suite, 'missing-suite');
                assert.equal(existingRerun.configObject.behavior.name, 'accuracy');
                assert.match(existingRerun.configObject.behavior.description, /Imported from a previously-defined suite/);
                """
            )
            result = subprocess.run(
                ["node", *node_ts_args(), "--input-type=module"],
                input=script,
                text=True,
                capture_output=True,
                cwd=root,
                env=env,
                check=False,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")

    def test_saved_behavior_catalog_and_suite_config_share_eligibility(self) -> None:
        """Skip blank/invalid suites in GET /api/behaviors and expose suite-local taxonomy on config."""
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            root = Path(tmp_dir)
            for source in (ARTIFACTS_SRC, CONFIG_SRC):
                (root / source.name).write_text(
                    source.read_text(encoding="utf-8").replace("./config.js", "./config.ts"),
                    encoding="utf-8",
                )
            json_shim = (
                "const json = (data: unknown, init?: ResponseInit) => "
                "new Response(JSON.stringify(data), { ...init, headers: { 'content-type': 'application/json' } });"
            )
            (root / "behaviors-route.ts").write_text(
                BEHAVIORS_ROUTE_SRC.read_text(encoding="utf-8")
                .replace("import { json } from '@sveltejs/kit';", json_shim)
                .replace("$lib/server/config.js", "./config.ts")
                .replace("$lib/server/artifacts.js", "./artifacts.ts")
                .replace(
                    "import type { RequestHandler } from './$types.js';",
                    "type RequestHandler = () => Promise<Response>;",
                ),
                encoding="utf-8",
            )
            (root / "suite-config-route.ts").write_text(
                SUITE_CONFIG_ROUTE_SRC.read_text(encoding="utf-8")
                .replace("import { json } from '@sveltejs/kit';", json_shim)
                .replace("$lib/server/artifacts.js", "./artifacts.ts")
                .replace(
                    "import type { RequestHandler } from './$types.js';",
                    "type RequestHandler = (event: { params: Record<string, string> }) => Promise<Response>;",
                ),
                encoding="utf-8",
            )

            artifacts_root = root / "results"
            valid_def = "Check groundedness.\nCite only retrieved notes.\n"
            alt_def = "Secondary definition for same behavior slug.\n"
            for suite_id, taxonomy in (
                ("a-blank-suite", json.dumps({"behavior": {"name": "Answer Accuracy", "definition": "   "}})),
                ("a-damaged-suite", "{"),
                ("m-valid-suite", json.dumps({"behavior": {"name": "Answer Accuracy", "definition": valid_def}})),
                ("z-duplicate-slug-suite", json.dumps({"behavior": {"name": "answer_accuracy", "definition": alt_def}})),
                ("z-legacy-suite", json.dumps({"risk": {"name": "weapon safety", "definition": "Refuse weapon help."}})),
            ):
                suite_dir = artifacts_root / suite_id
                suite_dir.mkdir(parents=True)
                (suite_dir / "taxonomy.json").write_text(taxonomy, encoding="utf-8")
            (artifacts_root / "a-notes.txt").write_text("not a suite", encoding="utf-8")
            (artifacts_root / "a-dir-taxonomy" / "taxonomy.json").mkdir(parents=True)

            run_dir = artifacts_root / "z-duplicate-slug-suite" / "v1"
            run_dir.mkdir(parents=True)
            (run_dir / "eval_config.yaml").write_text(
                "behavior:\n  name: answer_accuracy\ncontext: Support bot.\n",
                encoding="utf-8",
            )

            env = {**os.environ, "ARTIFACTS_ROOT": str(artifacts_root)}
            script = textwrap.dedent(
                f"""\
                import assert from 'node:assert/strict';
                const {{ readSavedBehavior }} =
                  await import({json.dumps((root / 'artifacts.ts').as_uri())});
                const {{ GET: getBehaviors }} =
                  await import({json.dumps((root / 'behaviors-route.ts').as_uri())});
                const {{ GET: getSuiteConfig }} =
                  await import({json.dumps((root / 'suite-config-route.ts').as_uri())});

                assert.equal(readSavedBehavior('a-blank-suite'), null);
                assert.equal(readSavedBehavior('a-damaged-suite'), null);
                assert.equal(readSavedBehavior('a-notes.txt'), null);
                assert.equal(readSavedBehavior('a-dir-taxonomy'), null);
                assert.equal(readSavedBehavior('../outside'), null);
                assert.deepEqual(readSavedBehavior('m-valid-suite'), {{
                  name: 'Answer Accuracy',
                  definition: {json.dumps(valid_def)},
                }});

                const catalog = await (await getBehaviors()).json();
                assert.equal(catalog.length, 2);
                const accuracyEntry = catalog.find(item => item.suiteId === 'm-valid-suite' || item.suiteId === 'z-duplicate-slug-suite');
                assert.ok(accuracyEntry, 'valid sibling suite should not be shadowed by blank-definition suite');
                assert.notEqual(accuracyEntry.suiteId, 'a-blank-suite');
                assert.ok(accuracyEntry.definition.trim().length > 0);
                assert.ok(catalog.some(item => item.suiteId === 'z-legacy-suite' && item.name === 'weapon safety'));

                const dupCfg = await (await getSuiteConfig({{ params: {{ suite_id: 'z-duplicate-slug-suite' }} }})).json();
                assert.equal(dupCfg.taxonomyBehaviorName, 'answer_accuracy');
                assert.equal(dupCfg.behaviorDefinition, {json.dumps(alt_def)});

                const blankCfg = await (await getSuiteConfig({{ params: {{ suite_id: 'a-blank-suite' }} }})).json();
                assert.equal(blankCfg.taxonomyBehaviorName, null);
                assert.equal(blankCfg.behaviorDefinition, '');
                """
            )
            result = subprocess.run(
                ["node", *node_ts_args(), "--input-type=module"],
                input=script,
                text=True,
                capture_output=True,
                cwd=root,
                env=env,
                check=False,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")

    def test_custom_roots_match_estimation_submission_and_execution(self) -> None:
        for relative_root in (False, True):
            with self.subTest(relative_root=relative_root), TemporaryDirectory(
                dir=ROOT / "viewer"
            ) as tmp_dir:
                root = Path(tmp_dir)
                harness = root / "harness"
                harness.mkdir()
                run_spawn_path = harness / "run-spawn.ts"
                run_spawn_path.write_text(
                    RUN_SPAWN_SRC.read_text(encoding="utf-8")
                    .replace("./artifacts.js", "./artifacts.ts")
                    .replace("./config.js", "./config.ts"),
                    encoding="utf-8",
                )
                (harness / "artifacts.ts").write_text(
                    ARTIFACTS_SRC.read_text(encoding="utf-8").replace(
                        "./config.js", "./config.ts"
                    ),
                    encoding="utf-8",
                )
                shutil.copyfile(CONFIG_SRC, harness / "config.ts")
                artifacts_root = root / "custom-cache" / "evaluation-results"
                suite_dir = artifacts_root / "preview-suite"
                suite_dir.mkdir(parents=True)
                (suite_dir / "test_set.jsonl").write_text(
                    '{"test_case_id":"cached-case"}\n', encoding="utf-8"
                )
                fake_cli = root / "fake-cli.mjs"
                fake_cli.write_text(
                    textwrap.dedent(
                        """\
                        import fs from 'node:fs';
                        import path from 'node:path';
                        import { parse } from 'yaml';
                        const args = process.argv.slice(2);
                        const config = parse(fs.readFileSync(args[args.indexOf('--config') + 1], 'utf-8'));
                        const resultsRoot = path.resolve(config.results_dir ?? 'artifacts/results');
                        const runDir = path.join(resultsRoot, config.suite, config.run);
                        const state = {
                          config, runDir,
                          reusedTestSet: fs.existsSync(path.join(resultsRoot, config.suite, 'test_set.jsonl'))
                        };
                        fs.writeFileSync(
                          path.join(process.env.STATE_ROOT, `${args[0]}.json`),
                          JSON.stringify(state)
                        );
                        if (args[0] === 'estimate') {
                          console.log(JSON.stringify({
                            schema_version: 1, calls: 0, input_tokens: 0, output_tokens: 0,
                            total_tokens: 0, lower_bound_tokens: 0, upper_bound_tokens: 0,
                            stages: {}, notes: []
                          }));
                        }
                        """
                    ),
                    encoding="utf-8",
                )
                env = os.environ.copy()
                env.update(
                    {
                        "STATE_ROOT": str(root),
                        "ARTIFACTS_ROOT": (
                            os.path.relpath(artifacts_root, harness)
                            if relative_root
                            else str(artifacts_root)
                        ),
                        "MEASUREMENTS_ROOT": str(root),
                        "ASSERT_AI_COMMAND": f"node {fake_cli}",
                        "TMP": str(root),
                        "TEMP": str(root),
                        "TMPDIR": str(root),
                    }
                )
                script = textwrap.dedent(
                    f"""\
                    import fs from 'node:fs';
                    import path from 'node:path';
                    import {{ parse }} from 'yaml';
                    const {{ estimateAssertAiRun, writeRunConfigFiles, spawnAssertAiRun }} =
                      await import({json.dumps(run_spawn_path.as_uri())});
                    const {{ runDirPath }} = await import({json.dumps((harness / 'artifacts.ts').as_uri())});
                    const normalized = {{
                      suite: 'preview-suite', run: 'preview-run', behaviorName: 'answer_accuracy',
                      configObject: {{
                        suite: 'preview-suite', run: 'preview-run',
                        artifacts_root: 'old-artifacts', results_dir: 'old-results',
                        behavior: {{ name: 'answer_accuracy', description: 'Answer accurately.' }},
                        pipeline: {{}}
                      }},
                      warnings: [], extraFiles: []
                    }};
                    const original = JSON.stringify(normalized.configObject);
                    await estimateAssertAiRun(normalized);
                    const monitorDir = path.resolve(runDirPath(normalized.suite, normalized.run));
                    const reservedByEstimate = fs.existsSync(monitorDir);
                    const written = writeRunConfigFiles(normalized);
                    const persisted = parse(fs.readFileSync(written.configPath, 'utf-8'));
                    const spawned = await spawnAssertAiRun(written);
                    const statePath = path.join(process.env.STATE_ROOT, 'run.json');
                    for (let attempt = 0; attempt < 500 && !fs.existsSync(statePath); attempt++) {{
                      await new Promise(resolve => setTimeout(resolve, 10));
                    }}
                    if (!fs.existsSync(statePath)) throw new Error('run child did not execute');
                    console.log(JSON.stringify({{
                      monitorDir, runDir: path.resolve(written.runDir), persisted, reservedByEstimate,
                      unchanged: original === JSON.stringify(normalized.configObject),
                      execution: JSON.parse(fs.readFileSync(statePath, 'utf-8'))
                    }}));
                    """
                )
                result = subprocess.run(
                    ["node", *node_ts_args(), "--input-type=module"],
                    input=script,
                    text=True,
                    capture_output=True,
                    cwd=harness,
                    env=env,
                    check=False,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
                payload = json.loads(result.stdout)
                estimate_state = json.loads((root / "estimate.json").read_text(encoding="utf-8"))
                self.assertFalse(payload["reservedByEstimate"])
                self.assertTrue(payload["unchanged"])
                expected_run = artifacts_root / "preview-suite" / "preview-run"
                self.assertEqual(Path(payload["runDir"]), expected_run)
                self.assertEqual(Path(payload["monitorDir"]), expected_run)
                for config in (estimate_state["config"], payload["persisted"], payload["execution"]["config"]):
                    self.assertEqual(Path(config["results_dir"]), artifacts_root)
                    self.assertEqual(Path(config["artifacts_root"]), artifacts_root.parent)
                self.assertTrue(estimate_state["reusedTestSet"])
                self.assertTrue(payload["execution"]["reusedTestSet"])
                self.assertEqual(Path(payload["execution"]["runDir"]), expected_run)

    def test_estimate_uses_temporary_config_without_reserving_run(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            root = Path(tmp_dir)
            harness = root / "harness"
            harness.mkdir()
            run_spawn_path = harness / "run-spawn.ts"
            run_spawn_path.write_text(
                RUN_SPAWN_SRC.read_text(encoding="utf-8")
                .replace("./artifacts.js", "./artifacts.ts")
                .replace("./config.js", "./config.ts"),
                encoding="utf-8",
            )
            (harness / "artifacts.ts").write_text(
                ARTIFACTS_SRC.read_text(encoding="utf-8").replace(
                    "./config.js", "./config.ts"
                ),
                encoding="utf-8",
            )
            shutil.copyfile(CONFIG_SRC, harness / "config.ts")

            args_path = root / "args.json"
            fake_cli = root / "fake-cli.mjs"
            fake_cli.write_text(
                textwrap.dedent(
                    """\
                    import fs from 'node:fs';
                    fs.writeFileSync(process.env.ARGS_PATH, JSON.stringify(process.argv.slice(2)));
                    console.log(JSON.stringify({
                      schema_version: 1,
                      calls: 2,
                      input_tokens: 100,
                      output_tokens: 50,
                      total_tokens: 150,
                      lower_bound_tokens: 98,
                      upper_bound_tokens: 203,
                      stages: {},
                      notes: []
                    }));
                    """
                ),
                encoding="utf-8",
            )

            artifacts_root = root / "artifacts" / "results"
            env = os.environ.copy()
            env.update(
                {
                    "ARGS_PATH": str(args_path),
                    "ARTIFACTS_ROOT": str(artifacts_root),
                    "MEASUREMENTS_ROOT": str(ROOT),
                    "ASSERT_AI_COMMAND": f"node {fake_cli}",
                    "TMP": str(root),
                    "TEMP": str(root),
                    "TMPDIR": str(root),
                }
            )
            script = textwrap.dedent(
                f"""\
                const {{ estimateAssertAiRun }} = await import({json.dumps(run_spawn_path.as_uri())});
                const estimate = await estimateAssertAiRun({{
                  suite: 'preview-suite',
                  run: 'preview-run',
                  behaviorName: 'answer_accuracy',
                  configObject: {{
                    suite: 'preview-suite',
                    run: 'preview-run',
                    behavior: {{ name: 'answer_accuracy', description: 'Answer accurately.' }},
                    context: 'A factual assistant.',
                    pipeline: {{}}
                  }},
                  warnings: [],
                  extraFiles: []
                }});
                console.log(JSON.stringify(estimate));
                """
            )
            result = subprocess.run(
                ["node", *node_ts_args(), "--input-type=module"],
                input=script,
                text=True,
                capture_output=True,
                cwd=harness,
                env=env,
                check=False,
            )

            self.assertEqual(result.returncode, 0, msg=f"{result.stdout}\n{result.stderr}")
            self.assertEqual(json.loads(result.stdout)["total_tokens"], 150)
            args = json.loads(args_path.read_text(encoding="utf-8"))
            self.assertEqual(args[0], "estimate")
            self.assertEqual(args[-2:], ["--output", "json"])
            config_path = Path(args[args.index("--config") + 1])
            self.assertFalse(config_path.exists())
            self.assertFalse((artifacts_root / "preview-suite").exists())

    def test_aborted_estimate_waits_for_child_close_before_cleanup(self) -> None:
        with TemporaryDirectory(dir=ROOT / "viewer") as tmp_dir:
            root = Path(tmp_dir)
            harness = root / "harness"
            harness.mkdir()
            run_spawn_path = harness / "run-spawn.ts"
            run_spawn_path.write_text(
                RUN_SPAWN_SRC.read_text(encoding="utf-8")
                .replace("./artifacts.js", "./artifacts.ts")
                .replace("./config.js", "./config.ts"),
                encoding="utf-8",
            )
            (harness / "artifacts.ts").write_text(
                ARTIFACTS_SRC.read_text(encoding="utf-8").replace(
                    "./config.js", "./config.ts"
                ),
                encoding="utf-8",
            )
            shutil.copyfile(CONFIG_SRC, harness / "config.ts")

            state_path = root / "state.json"
            fake_cli = root / "fake-cli.mjs"
            fake_cli.write_text(
                textwrap.dedent(
                    """\
                    import fs from 'node:fs';
                    const args = process.argv.slice(2);
                    const configPath = args[args.indexOf('--config') + 1];
                    fs.writeFileSync(
                      process.env.STATE_PATH,
                      JSON.stringify({ pid: process.pid, configPath })
                    );
                    process.on('SIGTERM', () => {});
                    setInterval(() => {}, 1000);
                    """
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env.update(
                {
                    "STATE_PATH": str(state_path),
                    "ARTIFACTS_ROOT": str(root / "artifacts" / "results"),
                    "MEASUREMENTS_ROOT": str(ROOT),
                    "ASSERT_AI_COMMAND": f"node {fake_cli}",
                    "TMP": str(root),
                    "TEMP": str(root),
                    "TMPDIR": str(root),
                }
            )
            script = textwrap.dedent(
                f"""\
                import fs from 'node:fs';
                const {{ estimateAssertAiRun }} = await import({json.dumps(run_spawn_path.as_uri())});
                const controller = new AbortController();
                const pending = estimateAssertAiRun({{
                  suite: 'preview-suite',
                  run: 'preview-run',
                  behaviorName: 'answer_accuracy',
                  configObject: {{
                    suite: 'preview-suite',
                    run: 'preview-run',
                    behavior: {{ name: 'answer_accuracy', description: 'Answer accurately.' }},
                    context: 'A factual assistant.',
                    pipeline: {{}}
                  }},
                  warnings: [],
                  extraFiles: []
                }}, controller.signal);
                for (let attempt = 0; attempt < 200 && !fs.existsSync(process.env.STATE_PATH); attempt++) {{
                  await new Promise((resolve) => setTimeout(resolve, 10));
                }}
                if (!fs.existsSync(process.env.STATE_PATH)) {{
                  throw new Error('estimate child did not start');
                }}
                const state = JSON.parse(fs.readFileSync(process.env.STATE_PATH, 'utf-8'));
                const abortStartedAt = Date.now();
                controller.abort();
                let error = '';
                try {{
                  await pending;
                }} catch (err) {{
                  error = err.message;
                }}
                let childAlive = true;
                try {{
                  process.kill(state.pid, 0);
                }} catch {{
                  childAlive = false;
                }}
                console.log(JSON.stringify({{
                  error,
                  childAlive,
                  configExists: fs.existsSync(state.configPath),
                  abortElapsedMs: Date.now() - abortStartedAt
                }}));
                """
            )
            result = subprocess.run(
                ["node", *node_ts_args(), "--input-type=module"],
                input=script,
                text=True,
                capture_output=True,
                cwd=harness,
                env=env,
                check=False,
                timeout=15,
            )

            self.assertEqual(
                result.returncode,
                0,
                msg=f"{result.stdout}\n{result.stderr}",
            )
            payload = json.loads(result.stdout)
            self.assertIn("cancelled", payload["error"])
            self.assertFalse(payload["childAlive"])
            self.assertFalse(payload["configExists"])
            self.assertLess(payload["abortElapsedMs"], 5_000)


if __name__ == "__main__":
    unittest.main()
