# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check which guarded modules each of several import probes loads, sharing one fresh interpreter.

A startup-import guard asks: does loading this entry point import a heavy package (openai, nltk,
duckdb, ...)? It needs a fresh interpreter, because modules other tests loaded into the pytest
worker would hide the import. One interpreter per probe is exact but slow; most of each run is
importing the same plugin stack again.

``probe_imports`` runs every probe in order in one ``python -I`` interpreter and records, after
each, which guarded modules are loaded. Imports are cumulative: whatever an earlier probe loaded
without pulling in a guarded module cannot pull one in for a later probe either. So until the
first probe that loads a guarded module, raises, or kills the interpreter, every result equals
what a fresh interpreter of its own would report. Probes from that point on are each run again in
an interpreter of their own, and that result is the verdict, so a passing run costs one
interpreter and a failing one still names exactly the probes that import the module themselves.
"""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import EntryPoint
from subprocess import TimeoutExpired, run

_RESULT_PREFIX = "@@nhx-import-probe@@ "

# Runs in the fresh interpreter. It imports only json, linecache, os, sys and traceback, which no
# guard targets. Each result goes out as soon as its probe finishes, through a copy of the original
# stdout, so a probe that redirects output or aborts the process cannot lose earlier results.
_CHILD = f"""
import json, linecache, os, sys, traceback

def run(label, source, namespace):
    filename = "<import probe " + label + ">"
    # Lets tracebacks quote the probe's lines.
    linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
    exec(compile(source, filename, "exec"), namespace)

config = json.loads(sys.stdin.read())
guarded = config["guarded"]
out = os.dup(1)
base = {{"__name__": "__import_probe__"}}
run("setup", config["setup"], base)
for probe in config["probes"]:
    error = None
    try:
        run(probe["name"], probe["code"], dict(base))
    except BaseException:
        error = traceback.format_exc()
    loaded = [name for name in guarded if name in sys.modules]
    result = {{"name": probe["name"], "loaded": loaded, "error": error}}
    os.write(out, ({_RESULT_PREFIX!r} + json.dumps(result) + "\\n").encode())
"""


@dataclass(frozen=True)
class ProbeOutcome:
    """What one probe imported, and how that was measured."""

    name: str
    loaded: tuple[str, ...]
    """Guarded modules the probe imported."""
    error: str | None
    """The probe's traceback, or how its interpreter ended, if it did not finish."""
    shared_run: str | None
    """What the shared interpreter saw, when the probe was run again in its own."""

    @property
    def ok(self) -> bool:
        return not self.loaded and self.error is None

    def report(self) -> str:
        """A failure message naming the probe, what it imported, and how that was measured."""
        if self.ok:
            return f"{self.name} imported no guarded module"
        lines = [f"{self.name} imported {', '.join(self.loaded)}" if self.loaded else f"{self.name} failed"]
        if self.error is not None:
            lines.append(self.error)
        if self.shared_run is not None:
            lines.append(
                f"(Measured in an interpreter of its own. In the one shared by all probes, {self.shared_run}.)"
            )
        return "\n".join(lines)


def entry_point_id(entry_point: EntryPoint) -> str:
    """The ``group:name`` label used for an entry point's probe and test id."""
    return f"{entry_point.group}:{entry_point.name}"


def entry_point_probe(entry_point: EntryPoint) -> str:
    """Probe code that loads ``entry_point`` the way the platform does."""
    return (
        "from importlib.metadata import EntryPoint\n"
        f"EntryPoint({entry_point.name!r}, {entry_point.value!r}, {entry_point.group!r}).load()\n"
    )


def probe_imports(
    probes: Mapping[str, str],
    guarded: Sequence[str],
    *,
    setup: str = "",
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 300,
) -> dict[str, ProbeOutcome]:
    """Run each probe in a fresh interpreter and report which ``guarded`` modules it imported.

    Args:
        probes: Python source to run, by name, in order. Each runs at module level in a namespace
            copied from ``setup``'s.
        guarded: Module names (exact ``sys.modules`` keys) the probes must not import.
        setup: Source run once per interpreter before the probes, e.g. an import hook.
        extra_env: Variables added to this process's environment for the interpreters.
        timeout: Seconds allowed for each interpreter.
    """
    env = {**os.environ, **(extra_env or {})}
    shared = _run(probes, guarded, setup, env, timeout)
    names = list(probes)
    # Exact up to the first probe that imported a guarded module, raised or ended the interpreter;
    # see the module docstring. Every probe from there on is judged in an interpreter of its own.
    first_bad = next((i for i, name in enumerate(names) if name not in shared or not shared[name].ok), len(names))
    outcomes = {name: shared[name] for name in names[:first_bad]}
    for name in names[first_bad:]:
        culprit = names[first_bad]
        seen = "this probe" if name == culprit else f"{culprit}, which ran before it,"
        alone = _run({name: probes[name]}, guarded, setup, env, timeout)[name]
        outcomes[name] = ProbeOutcome(
            name=name, loaded=alone.loaded, error=alone.error, shared_run=f"{seen} {_summary(shared.get(culprit))}"
        )
    return outcomes


def _summary(outcome: ProbeOutcome | None) -> str:
    if outcome is None:
        return "ended the interpreter"
    if outcome.loaded:
        return f"imported {', '.join(outcome.loaded)}"
    return "raised an error"


def _run(
    probes: Mapping[str, str], guarded: Sequence[str], setup: str, env: Mapping[str, str], timeout: float
) -> dict[str, ProbeOutcome]:
    config = json.dumps(
        {"guarded": list(guarded), "setup": setup, "probes": [{"name": n, "code": c} for n, c in probes.items()]}
    )
    try:
        result = run(
            [sys.executable, "-I", "-c", _CHILD],
            input=config,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=timeout,
            check=False,
        )
        stdout, ending = result.stdout, f"exit status {result.returncode}"
        stderr = result.stderr
    except TimeoutExpired as expired:
        stdout = _text(expired.stdout)
        stderr = _text(expired.stderr)
        ending = f"timed out after {timeout:g}s"
    outcomes: dict[str, ProbeOutcome] = {}
    for line in stdout.splitlines():
        if line.startswith(_RESULT_PREFIX):
            data = json.loads(line[len(_RESULT_PREFIX) :])
            outcomes[data["name"]] = ProbeOutcome(
                name=data["name"], loaded=tuple(data["loaded"]), error=data["error"], shared_run=None
            )
    unfinished = next((name for name in probes if name not in outcomes), None)
    if unfinished is not None and len(probes) == 1:
        outcomes[unfinished] = ProbeOutcome(
            name=unfinished,
            loaded=(),
            error=f"The interpreter ended ({ending}) before the probe finished.\n{stderr[-4000:]}",
            shared_run=None,
        )
    return outcomes


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""
