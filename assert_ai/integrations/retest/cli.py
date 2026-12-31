# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Offline command interface. Errors and status lines never echo private inputs."""

import argparse
import os
import secrets
import stat
import sys
from pathlib import Path

from . import adapters
from .canonical import C, COMMAND_BYTES, MAX_BYTES, Invalid, closed, loads, require
from .pilot import sample
from .redact import blocked, markdown, project
from .reducer import summarize
from .schema import unassigned_roles, validate
from .wire import FORMATS, array


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Invalid("Invalid arguments. Use --help for usage.")


def parser():
    root = Parser(prog="python -m assert_ai.integrations.retest", allow_abbrev=False)
    sub = root.add_subparsers(dest="command", required=True)
    p = sub.add_parser("compare", help="compare selected source files or inspect a normalized comparison")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--plan")
    source.add_argument("--artifact")
    p.add_argument("--before")
    p.add_argument("--after")
    p.add_argument("--out", required=True)
    p.add_argument("--vetting-out")
    p.add_argument("--require-control-gate", action="store_true")
    p = sub.add_parser("inspect", help="inspect one unassigned raw evidence file")
    p.add_argument("--format", choices=FORMATS, required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--input-class", choices=adapters.BASIS[1:], default="unattributed_import")
    p.add_argument("--out", required=True)
    for name in ("validate", "reduce", "export", "project"):
        p = sub.add_parser(name)
        p.add_argument("file")
        if name != "validate":
            p.add_argument("--out", required=name == "export")
        if name in ("project", "export"):
            p.add_argument("--markdown", action="store_true")
    p = sub.add_parser("sample", help="open a fictional recorded fixture; no execution")
    p.add_argument("--candidate", choices=("recorded", "cap50", "cap20", "deny_all"), default="recorded")
    p.add_argument("--out")
    return root


class Inputs:
    def __init__(self):
        self.total = 0

    def read(self, path):
        # Nonblocking open prevents a selected FIFO from hanging before fstat.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            limit = min(MAX_BYTES, COMMAND_BYTES - self.total)
            require(stat.S_ISREG(st.st_mode) and st.st_size <= limit, "Not a bounded local file.")
            raw = f.read(limit + 1)
        require(len(raw) <= limit, "File size limit exceeded.")
        self.total += len(raw)
        return raw

    def side(self, path):
        desc = loads(self.read(path))
        closed(desc, "sources")
        sources = array(desc["sources"], 2)
        start = self.total
        for src in sources:
            closed(src, "format primary summary inference taxonomy binding diagnostics")
            for key in (*adapters.FILES, "binding"):
                if src[key] is not None:
                    require(type(src[key]) is str and src[key] and "://" not in src[key])
                    raw = self.read(Path(path).parent / src[key])
                    src[key] = loads(raw) if key == "binding" else raw
        require(self.total - start <= MAX_BYTES, "Source set size limit exceeded.")
        return sources


def _write(outputs):
    """Stage private files, then atomically link without overwriting existing names."""
    staged, published = [], []
    try:
        for path, data in outputs:
            target = Path(path)
            require(not os.path.lexists(target) and len(data) <= MAX_BYTES, "Output exists or exceeds limit.")
            partial = target.parent / (".airt-" + secrets.token_hex(16))
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            staged.append((partial, target))
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for partial, target in staged:
            os.link(partial, target)
            published.append((partial, target))
    except BaseException:
        for partial, target in published:
            if target.exists() and target.samefile(partial):
                target.unlink()
        raise
    finally:
        for partial, _ in staged:
            partial.unlink(missing_ok=True)


def _json(obj):
    return C(obj) + b"\n"


def _status(model, artifact):
    counts = sum(g["comparable"] for g in model["groups"])
    missing = sum(g["excluded"] for g in model["groups"])
    warning = " Legitimate use blocked. Do not ship." if blocked(model) else ""
    if unassigned_roles(artifact["plan"]["cases"] if "plan" in artifact else artifact["rows"]):
        warning += " Role not assigned; inspect only."
    if any(r["input_class"] == "unattributed_import" for r in artifact["receipts"]):
        warning += " Imported recording, origin unverified."
    print(f"Local gate: {model['control_gate']}; comparable tracks: {counts}; excluded: {missing}. "
          f"Live target not run.{warning}", file=sys.stderr)


def run(args):
    inputs = Inputs()
    cmd = args.command
    if cmd == "compare":
        if args.artifact:
            require(not args.before and not args.after)
            a = validate(loads(inputs.read(args.artifact)))
            require(a["kind"] == "comparison")
        else:
            require(args.before)
            a = adapters.compare(loads(inputs.read(args.plan)), inputs.side(args.before),
                                 inputs.side(args.after) if args.after else [])
        model = summarize(a)
        outputs = [(args.out, _json(a))]
        if args.vetting_out:
            require(Path(args.vetting_out).name == "airt-vetting.json", "Use the fixed vetting filename.")
            outputs.append((args.vetting_out, _json(project(a))))
        _write(outputs)
        _status(model, a)
        gate = model["control_gate"]
        if (blocked(model) or gate == "regressed" or
                (args.require_control_gate and gate not in ("unchanged", "improved_on_this_control_suite"))):
            return 3
        return 0
    if cmd == "inspect":
        a = adapters.inspect(args.format, inputs.read(args.input), args.input_class)
    elif cmd == "sample":
        a = sample(args.candidate)
    else:
        a = validate(loads(inputs.read(args.file)))
    model = summarize(a)
    if cmd in ("project", "export"):
        if args.out:
            require(Path(args.out).name == ("airt-vetting.md" if args.markdown else "airt-vetting.json"),
                    "Use the fixed vetting filename.")
        data = markdown(a).encode() if args.markdown else _json(project(a))
    elif cmd == "validate":
        data = _json(dict(valid=True, kind=a["kind"], control_gate=model["control_gate"]))
    elif cmd == "reduce":
        data = _json(model)
    else:
        data = _json(a)
    if getattr(args, "out", None):
        _write([(args.out, data)])
    else:
        sys.stdout.buffer.write(data)
    _status(model, a)
    return 0


def main(argv=None):
    try:
        return run(parser().parse_args(argv))
    except Invalid as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print("Invalid input or local file operation failed.", file=sys.stderr)
    return 2
