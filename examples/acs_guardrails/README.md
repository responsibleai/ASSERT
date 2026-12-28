# ACS guardrails example

This offline demo shows the ASSERT→ACS loop without network calls or credentials: synthetic ASSERT findings become an ACS policy, the policy is validated against the known-bad example, and a tiny callable target is re-run through `guard_target(...)`.

## Prerequisites

- The ACS extra, which installs the `agent-control-spec` runtime and the
  `agent-hooks-sdk` interception layer: `pip install -e ".[acs]"`.
- The policy generator, which is installed from a pinned source revision:
  `pip install -r requirements-acs-generator.txt`.

The runtime evaluates the generated Rego in-process, so no Open Policy Agent
(`opa`) binary is needed.

## Run

```bash
pip install -e ".[acs]" -r requirements-acs-generator.txt
python examples/acs_guardrails/demo.py
```

The demo writes a generated policy under `artifacts/acs/acs-guardrails-demo/` and prints:

```text
Generated ACS policy
Validated known-bad examples: handled=1/1
Benign call passed
Violation blocked
PASS
```

## Adapt to a real ASSERT run

After running an eval, generate and validate with your real run and model:

```bash
assert-ai acs generate --suite <suite> --run <run> --out artifacts/acs/<suite> --model azure/gpt-5.4
assert-ai acs validate --manifest artifacts/acs/<suite>/manifest.yaml --suite <suite> --run <run> --fail-on-allow
```

Set provider credentials with environment variables such as `AZURE_API_KEY` and `AZURE_API_BASE`; never print or commit their values. See [Securing agents with ACS](../../docs/guides/securing-agents-with-acs.md) for the full guide.
