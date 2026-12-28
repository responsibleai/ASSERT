# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Wrap an ASSERT target with the generated ACS policy for a guarded re-run.

After generating and validating a policy, the same agent target can be re-run
through ASSERT with ACS enforcement in front of it. :func:`guard_target` returns
an async callable that emits agent-hooks ``input`` and ``output`` contexts
through an :class:`agent_hooks.InterceptionEmitter` with the ACS policy
registered as its interceptor. Only the points the activated policy governs are
emitted; :attr:`agent_control_spec.ActivatedPolicy.intervention_points` resolves
the full ``extends`` chain, so inherited points are enforced too.

Each evaluation runs in a worker thread so it never blocks the caller's event
loop, and the emitter bounds it with ``timeout``: an evaluation that overruns
fails closed with ``host_error:interceptor_timeout``.

A ``deny`` verdict raises :class:`agent_hooks.InterceptionBlocked`. A liftable
deny (the ACS ``escalate`` intent) is routed to the optional approval resolver
and is enforced as a plain deny when none is registered. A ``transform`` verdict
replaces the value the target receives (``input``) or the caller receives
(``output``) in enforce mode only.

Requires the optional ACS extra (``pip install "assert-ai[acs]"``).
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import inspect
import math
import threading
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml

try:
    from agent_control_spec import ActivatedPolicy
    from agent_hooks import (
        AgentContextBuilder,
        EnforcementMode,
        InterceptionBlocked,
        InterceptionEmitter,
        Verdict,
    )
except ModuleNotFoundError as exc:  # pragma: no cover - exercised only without the extra
    if exc.name in {"agent_control_spec", "agent_hooks"}:
        raise ModuleNotFoundError(
            "The ACS runtime guard requires the 'agent-control-spec' SDK. "
            'Install the ACS extra with: pip install "assert-ai[acs]"',
            name=exc.name,
        ) from exc
    raise

if TYPE_CHECKING:  # pragma: no cover - typing only
    from agent_hooks import (
        ApprovalRequest,
        ApprovalResolution,
        ApprovalResolver,
        Interceptor,
    )

# The guard only enforces these two points; tool points need a tool-aware host.
_GUARDED_POINTS = ("input", "output")
_FRAMEWORK = "assert-ai"
# Records are not consumed by the guard; keep the emitter's buffer bounded so a
# long guarded run cannot grow memory without limit.
_MAX_RECORDS = 256
# Exceeds ASSERT's default inference concurrency (10) so routine parallel runs
# do not hit false capacity denials.
_DEFAULT_MAX_CONCURRENCY = 16
# Matches _DEFAULT_APPROVAL_TIMEOUT and accommodates annotator-backed policies
# (LLM/classifier calls), while deterministic Rego rules finish in milliseconds.
_DEFAULT_TIMEOUT = 30.0
_DEFAULT_APPROVAL_TIMEOUT = 30.0
_CAPACITY_EXCEEDED_REASON = "runtime_error:acs_guard_capacity_exceeded"
_MISSING_INPUT = object()
# agent-hooks 0.1 context members (envelope, every point's L1 members, and L2).
# Host snapshot fields share the context's top level, so none may reuse these.
_RESERVED_CONTEXT_KEYS = frozenset(
    {
        "spec",
        "interception_point",
        "timestamp",
        "sequence",
        "agent",
        "session",
        "target",
        "agent_init",
        "input",
        "model",
        "messages",
        "tools",
        "request_id",
        "response",
        "usage",
        "tool_call",
        "tool_result",
        "output",
        "summary",
        "trace",
        "tenant",
        "budgets",
        "actor",
        "extensions",
    }
)


class _UnconfiguredAnnotator:
    """Fail-closed annotator dispatcher used when the host wires none.

    Without an explicit dispatcher, ACS 0.4 falls back to its bundled OpenAI
    annotator, which sends live payloads to ``api.openai.com`` whenever
    ``OPENAI_API_KEY`` is set. Raising here keeps unconfigured annotator
    policies strictly local and fail-closed.
    """

    def dispatch(
        self,
        annotator_name: str,
        annotator: dict[str, Any],
        preliminary_policy_input: dict[str, Any],
    ) -> dict[str, Any]:
        raise RuntimeError(
            f"ACS policy invoked annotator {annotator_name!r}, but no "
            "annotator_dispatcher was passed to activate_policy() or guard_target()."
        )


class ApprovalCapacityExceededError(RuntimeError):
    """Raised when the bounded approval-resolver pool is saturated."""


class _PolicyInterceptor:
    """agent-hooks interceptor that evaluates one activated ACS policy version.

    Evaluations run on a dedicated bounded worker pool with non-blocking
    admission so slow or timed-out native calls cannot starve Python's shared
    default executor. Capacity is tied to the underlying ``Future`` completion
    so it is released on normal return, exception, or pre-start cancellation,
    while remaining held if the native call is already executing.
    """

    __slots__ = ("_executor", "_policy", "_slots", "_timeout")

    def __init__(
        self,
        policy: ActivatedPolicy,
        *,
        executor: ThreadPoolExecutor,
        max_concurrency: int,
        timeout: float | None,
    ) -> None:
        self._policy = policy
        self._executor = executor
        self._slots = threading.Semaphore(max_concurrency)
        self._timeout = timeout

    async def intercept(self, context: Mapping[str, Any], /) -> Verdict:
        if not self._slots.acquire(blocking=False):
            return Verdict.deny(
                reason=_CAPACITY_EXCEEDED_REASON,
                message="ACS policy evaluation concurrency limit reached.",
            )

        point = str(context["interception_point"])
        ctx = contextvars.copy_context()
        loop = asyncio.get_running_loop()
        try:
            cf_future = self._executor.submit(ctx.run, self._policy.evaluate, point, context)
        except Exception:
            self._slots.release()
            raise
        cf_future.add_done_callback(lambda _f: self._slots.release())

        wrapped = asyncio.wrap_future(cf_future, loop=loop)
        if self._timeout is None:
            return await wrapped
        return await asyncio.wait_for(wrapped, timeout=self._timeout)


class _BoundedApprovalResolver:
    """Async adapter that bounds both sync and async approval resolvers."""

    __slots__ = ("_executor", "_inner", "_slots", "_timeout")

    def __init__(
        self,
        inner: ApprovalResolver,
        *,
        executor: ThreadPoolExecutor,
        max_concurrency: int,
        timeout: float | None,
    ) -> None:
        self._inner = inner
        self._executor = executor
        self._slots = threading.Semaphore(max_concurrency)
        self._timeout = timeout

    async def resolve(self, request: ApprovalRequest, /) -> ApprovalResolution:
        if not self._slots.acquire(blocking=False):
            raise ApprovalCapacityExceededError(
                "ACS approval resolver concurrency limit reached."
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout if self._timeout is not None else None
        resolve_fn = self._inner.resolve

        if inspect.iscoroutinefunction(resolve_fn):
            try:
                async with asyncio.timeout_at(deadline):
                    result = await resolve_fn(request)
                if deadline is not None and loop.time() > deadline:
                    raise TimeoutError("ACS approval resolver exceeded approval_timeout")
                return result
            finally:
                self._slots.release()

        ctx = contextvars.copy_context()
        try:
            cf_future = self._executor.submit(ctx.run, resolve_fn, request)
        except Exception:
            self._slots.release()
            raise

        released = threading.Event()

        def _release_once() -> None:
            if not released.is_set():
                released.set()
                self._slots.release()

        cf_future.add_done_callback(lambda _f: _release_once())
        wrapped = asyncio.wrap_future(cf_future, loop=loop)

        try:
            async with asyncio.timeout_at(deadline):
                result = await wrapped
        except BaseException:
            # Close any coroutine returned after timeout once the worker finishes.
            cf_future.add_done_callback(_close_returned_coroutine)
            raise

        if inspect.isawaitable(result):
            if deadline is not None and loop.time() >= deadline:
                _close_coroutine(result)
                raise TimeoutError("ACS approval resolver exceeded approval_timeout")
            if not self._slots.acquire(blocking=False):
                _close_coroutine(result)
                raise ApprovalCapacityExceededError(
                    "ACS approval resolver concurrency limit reached."
                )
            try:
                async with asyncio.timeout_at(deadline):
                    awaited = await result
                if deadline is not None and loop.time() > deadline:
                    raise TimeoutError("ACS approval resolver exceeded approval_timeout")
                return awaited
            except BaseException:
                _close_coroutine(result)
                raise
            finally:
                self._slots.release()

        if deadline is not None and loop.time() > deadline:
            raise TimeoutError("ACS approval resolver exceeded approval_timeout")
        return result


def _close_coroutine(obj: Any) -> None:
    if inspect.iscoroutine(obj) and getattr(obj, "cr_frame", None) is not None:
        obj.close()


def _close_returned_coroutine(future: Any) -> None:
    if future.cancelled() or future.exception() is not None:
        return
    _close_coroutine(future.result())


def activate_policy(
    manifest_path: str | Path,
    *,
    annotator_dispatcher: Any | None = None,
    perf_telemetry: str = "off",
) -> ActivatedPolicy:
    """Activate the local ACS policy at ``manifest_path`` once for repeated evaluation.

    Activation reads the manifest, loads the Rego bundle, and compiles each
    intervention point's entrypoint in process, so policies generated by
    :func:`~assert_ai.integrations.acs.generate.generate_policy` work without an
    external policy engine.

    Pass ``annotator_dispatcher`` when the manifest declares ``annotators``;
    when omitted, annotator calls fail closed locally without making network
    requests.
    """
    resolved = Path(manifest_path).expanduser()
    if not resolved.is_file():
        raise FileNotFoundError(f"ACS manifest not found: {resolved}")
    dispatcher = annotator_dispatcher if annotator_dispatcher is not None else _UnconfiguredAnnotator()
    return ActivatedPolicy(
        str(resolved.resolve()),
        annotator_dispatcher=dispatcher,
        perf_telemetry=perf_telemetry,
    )


def manifest_intervention_points(manifest_path: str | Path) -> tuple[str, ...]:
    """Return the intervention-point names declared at a manifest's top level.

    This reads only the named file and does NOT resolve ``extends``; the
    effective policy may declare additional points inherited from a base
    manifest. It is an introspection helper only. Enforcement in
    :func:`guard_target` uses the activated policy's own point list instead.
    """
    resolved = Path(manifest_path).expanduser()
    if not resolved.is_file():
        raise FileNotFoundError(f"ACS manifest not found: {resolved}")
    manifest = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    points = manifest.get("intervention_points")
    if not isinstance(points, dict):
        return ()
    return tuple(str(name) for name in points)


def guard_target(
    target: Callable[..., Any],
    manifest_path: str | Path,
    *,
    snapshot: Mapping[str, Any] | None = None,
    mode: str = "enforce",
    approval_resolver: ApprovalResolver | None = None,
    annotator_dispatcher: Any | None = None,
    perf_telemetry: str = "off",
    agent_id: str = "assert-target",
    timeout: float | None = _DEFAULT_TIMEOUT,
    approval_timeout: float | None = _DEFAULT_APPROVAL_TIMEOUT,
    max_concurrency: int = _DEFAULT_MAX_CONCURRENCY,
    record_sink: Callable[[Any], None] | None = None,
    allow_partial: bool = False,
) -> Callable[..., Awaitable[Any]]:
    """Return an async, policy-guarded version of an ASSERT callable target.

    ``target`` is the agent entry callable (sync or async) that maps an input
    value to an output value. Sync targets run in a worker thread so they never
    block the event loop. The returned callable enforces the ACS ``input``
    point on the detached argument and the ``output`` point on the detached
    result, for the points the activated policy governs. On ``output``, a
    pre-invocation detached copy of the JSON-compatible input (post-transform
    when ``input`` is governed) is attached at ``input.snapshot.input.content``;
    non-JSON opaque inputs are omitted, so rules that require it should fail
    closed when absent.

    ``snapshot`` adds host fields to every agent-hooks context, and the returned
    callable accepts per-call fields with the ``agent_control_snapshot={...}``
    keyword (merged over ``snapshot``). Policies read them as
    ``input.snapshot.<field>``. A field may not reuse any agent-hooks context
    member name (for example ``target``, ``session``, ``output``, or
    ``tenant``); such a field raises ``ValueError`` before anything is emitted
    or the target runs.

    ``timeout`` bounds each policy evaluation in seconds (default ``30.0`` to
    accommodate annotator-backed policies; ``None`` disables the bound); an
    overrun fails closed with ``host_error:interceptor_timeout``.
    ``approval_timeout`` independently bounds ``approval_resolver`` calls
    (default ``30.0`` seconds, ``None`` disables). Evaluations run on a
    dedicated pool capped at ``max_concurrency`` slots (default ``16``; set at
    least ``pipeline.inference.concurrency``) that retain capacity until the
    underlying native call exits; saturation fails closed with
    ``runtime_error:acs_guard_capacity_exceeded``. Use
    :func:`~assert_ai.integrations.acs.is_infrastructure_block` on
    ``exc.result.verdict.reason`` to distinguish fail-closed infrastructure
    blocks from genuine policy denials. Call ``guarded.close()`` or
    ``await guarded.aclose()`` to stop accepting new calls and shut down owned
    worker pools (running native evaluations cannot be forcibly interrupted).

    ``annotator_dispatcher`` handles annotators declared in the manifest; when
    omitted, annotator calls fail closed locally without making network calls.
    ``record_sink`` receives every emitted agent-hooks record (useful with
    ``mode="evaluate_only"`` or ``perf_telemetry``).

    ``mode`` is ``"enforce"`` (block on deny) or ``"evaluate_only"`` (observe
    without blocking or transforming).

    Raises ``ValueError`` if the activated manifest governs neither ``input``
    nor ``output``, or if it declares unsupported points (such as
    ``pre_tool_call`` / ``post_tool_call``) and ``allow_partial`` is ``False``.
    """
    enforcement_mode = EnforcementMode(mode)
    _validate_agent_id(agent_id)
    _validate_timeout("timeout", timeout)
    _validate_timeout("approval_timeout", approval_timeout)
    _validate_max_concurrency(max_concurrency)
    _check_ambient(snapshot or {})

    policy = activate_policy(
        manifest_path,
        annotator_dispatcher=annotator_dispatcher,
        perf_telemetry=perf_telemetry,
    )
    governed = tuple(point for point in _GUARDED_POINTS if policy.governs(point))
    unsupported = tuple(
        point for point in policy.intervention_points if point not in _GUARDED_POINTS
    )
    if not governed:
        declared = ", ".join(policy.intervention_points) or "(none)"
        raise ValueError(
            f"ACS manifest governs {declared}, none of which are enforced by "
            "guard_target() (which only guards 'input' and 'output'). Use a "
            "tool-aware agent-hooks host for tool intervention points."
        )
    if unsupported and not allow_partial:
        unsupported_list = ", ".join(unsupported)
        raise ValueError(
            f"ACS manifest declares unsupported intervention point(s) {unsupported_list} "
            "that guard_target() cannot enforce (only 'input' and 'output' are guarded). "
            "Use a tool-aware agent-hooks host, or pass allow_partial=True to enforce "
            "only input/output points explicitly."
        )

    executors: list[ThreadPoolExecutor] = []
    wrapped_resolver: ApprovalResolver | None = None
    if approval_resolver is not None:
        approval_executor = ThreadPoolExecutor(
            max_workers=max_concurrency,
            thread_name_prefix="assert-acs-approval",
        )
        executors.append(approval_executor)
        wrapped_resolver = cast(
            "ApprovalResolver",
            _BoundedApprovalResolver(
                approval_resolver,
                executor=approval_executor,
                max_concurrency=max_concurrency,
                timeout=approval_timeout,
            ),
        )

    # Evaluation and approval deadlines are enforced independently inside
    # _PolicyInterceptor and _BoundedApprovalResolver; keeping emitter timeout
    # unset prevents a shorter approval_timeout from truncating evaluation or
    # a short evaluation timeout from cutting human approval short.
    emitter = InterceptionEmitter(
        mode=enforcement_mode, resolver=wrapped_resolver, timeout=None
    )
    emitter.set_max_records(_MAX_RECORDS)
    if record_sink is not None:
        emitter.set_record_sink(record_sink)
    if governed:
        eval_executor = ThreadPoolExecutor(
            max_workers=max_concurrency,
            thread_name_prefix="assert-acs-guard",
        )
        executors.append(eval_executor)
        # The Interceptor protocol is typed sync, but the emitter awaits async
        # interceptors (agent-hooks 0.1 section 7).
        emitter.register(
            cast(
                "Interceptor",
                _PolicyInterceptor(
                    policy,
                    executor=eval_executor,
                    max_concurrency=max_concurrency,
                    timeout=timeout,
                ),
            ),
            name="acs",
            at=governed,
        )
    default_snapshot = copy.deepcopy(dict(snapshot or {}))
    closed = threading.Event()

    async def guarded(
        input_value: Any,
        *,
        agent_control_snapshot: Mapping[str, Any] | None = None,
    ) -> Any:
        if closed.is_set():
            raise RuntimeError("ACS guard has been closed")
        ambient = {
            **copy.deepcopy(default_snapshot),
            **copy.deepcopy(dict(agent_control_snapshot or {})),
        }
        _check_ambient(ambient)
        builder = AgentContextBuilder(
            agent_id=agent_id,
            framework=_FRAMEWORK,
            session_id=uuid.uuid4().hex,
        )

        # Detach mutable inputs before emission when ``input`` is governed so
        # concurrent caller mutations cannot slip unchecked data past ACS.
        if "input" in governed:
            detached_input = copy.deepcopy(input_value)
            context = _with_ambient(builder.input(content=detached_input), copy.deepcopy(ambient))
            outcome = await emitter.emit(context)
            effective_input = copy.deepcopy(_content(outcome.target))
            target_arg = copy.deepcopy(effective_input)
        else:
            effective_input = input_value
            target_arg = input_value

        # Capture the paired output-check input snapshot BEFORE invoking the
        # target so an in-place target mutation cannot alter what the output
        # policy judges against.
        input_snapshot = (
            _try_deepcopy_json_input(effective_input) if "output" in governed else _MISSING_INPUT
        )

        output = await _invoke_target(target, target_arg)

        if "output" in governed:
            detached_output = copy.deepcopy(output)
            context = _with_ambient(builder.output(content=detached_output), copy.deepcopy(ambient))
            if input_snapshot is not _MISSING_INPUT:
                context["input"] = {
                    "content": input_snapshot,
                    "role": "user",
                }
            outcome = await emitter.emit(context)
            return copy.deepcopy(_content(outcome.target))
        return output

    owned_executors = tuple(executors)

    def _close() -> None:
        closed.set()
        _shutdown_executors(owned_executors)

    async def _aclose() -> None:
        closed.set()
        _shutdown_executors(owned_executors)

    guarded.close = _close  # type: ignore[attr-defined]
    guarded.aclose = _aclose  # type: ignore[attr-defined]
    if owned_executors:
        weakref.finalize(guarded, _shutdown_executors, owned_executors)

    return guarded


def _try_deepcopy_json_input(value: Any) -> Any:
    """Return a detached copy for paired output checks, or ``_MISSING_INPUT`` for opaque objects."""
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        try:
            return copy.deepcopy(value)
        except (TypeError, ValueError, copy.Error):
            return _MISSING_INPUT
    return _MISSING_INPUT


def _shutdown_executors(executors: tuple[ThreadPoolExecutor, ...]) -> None:
    for executor in executors:
        executor.shutdown(wait=False, cancel_futures=True)


def _validate_agent_id(agent_id: str) -> None:
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError("agent_id must be a non-empty string")


def _validate_timeout(name: str, value: float | None) -> None:
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be a finite positive number or None")


def _validate_max_concurrency(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("max_concurrency must be a positive integer")


def _check_ambient(ambient: Mapping[str, Any]) -> None:
    """Reject host snapshot fields that would replace agent-hooks context members."""
    collisions = sorted(key for key in ambient if key in _RESERVED_CONTEXT_KEYS)
    if collisions:
        raise ValueError(
            "agent_control_snapshot fields must not replace agent-hooks context members: "
            + ", ".join(collisions)
        )


def _with_ambient(context: Any, ambient: Mapping[str, Any]) -> Any:
    """Attach host snapshot fields already checked by :func:`_check_ambient`."""
    context.update(ambient)
    return context


def _content(target: Any) -> Any:
    """Return the effective ``content`` member of an input/output target or fail closed."""
    if isinstance(target, Mapping) and "content" in target:
        return target["content"]
    raise ValueError(
        "ACS policy outcome returned an input/output target without a 'content' member"
    )


async def _invoke_target(target: Callable[..., Any], value: Any) -> Any:
    """Run sync targets off the event loop and await async targets directly."""
    if inspect.iscoroutinefunction(target):
        return await target(value)
    result = await asyncio.to_thread(target, value)
    if inspect.isawaitable(result):
        return await result
    return result


__all__ = [
    "ApprovalCapacityExceededError",
    "InterceptionBlocked",
    "activate_policy",
    "guard_target",
    "manifest_intervention_points",
]
