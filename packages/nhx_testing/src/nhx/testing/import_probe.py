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

After each probe the interpreter restores ``os.environ`` and the working directory, so a probe
cannot steer a later one through them. Other process state (``sys.path``, module attributes,
patches) is not restored: probes must not change it in ways that alter what a later probe imports.
A nonzero exit status once every probe has reported is blamed on no probe in particular, so each
is run again alone.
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
# stdout, so a probe that redirects output or aborts the process cannot lose earlier results. Each
# record starts on a fresh line, in case a probe's output did not end with one.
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
environ = dict(os.environ)
cwd = os.getcwd()
for probe in config["probes"]:
    error = None
    try:
        run(probe["name"], probe["code"], dict(base))
    except BaseException:
        error = traceback.format_exc()
    loaded = [name for name in guarded if name in sys.modules]
    if dict(os.environ) != environ:
        os.environ.clear()
        os.environ.update(environ)
    os.chdir(cwd)
    result = {{"name": probe["name"], "loaded": loaded, "error": error}}
    os.write(out, ("\\n" + {_RESULT_PREFIX!r} + json.dumps(result) + "\\n").encode())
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
    shared, ending = _run(probes, guarded, setup, env, timeout)
    names = list(probes)
    # Exact up to the first probe that imported a guarded module, raised or ended the interpreter;
    # see the module docstring. Every probe from there on is judged in an interpreter of its own.
    first_bad = next((i for i, name in enumerate(names) if name not in shared or not shared[name].ok), None)
    if first_bad is not None:
        culprit = names[first_bad]
        found = _summary(shared.get(culprit), ending)
        seen = {name: f"{culprit}, which ran before it, {found}" for name in names[first_bad + 1 :]}
        seen[culprit] = f"this probe {found}"
    elif ending is not None:
        # Every probe reported, so the failing exit came after them all: judge each one alone.
        first_bad = 0
        seen = {name: f"the interpreter ended with {ending} after every probe had finished" for name in names}
    else:
        return shared
    outcomes = {name: shared[name] for name in names[:first_bad]}
    for name in names[first_bad:]:
        alone, _ = _run({name: probes[name]}, guarded, setup, env, timeout)
        outcomes[name] = ProbeOutcome(
            name=name, loaded=alone[name].loaded, error=alone[name].error, shared_run=seen[name]
        )
    return outcomes


def _summary(outcome: ProbeOutcome | None, ending: str | None) -> str:
    if outcome is None:
        return f"ended the interpreter ({ending or 'exit status 0'})"
    if outcome.loaded:
        return f"imported {', '.join(outcome.loaded)}"
    return "raised an error"


def _run(
    probes: Mapping[str, str], guarded: Sequence[str], setup: str, env: Mapping[str, str], timeout: float
) -> tuple[dict[str, ProbeOutcome], str | None]:
    """Run the probes in one interpreter; return their results and how it ended, if not cleanly.

    A single probe always gets a result: a failing exit or a missing record becomes its error.
    """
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
        stdout, stderr = result.stdout, result.stderr
        ending = None if result.returncode == 0 else f"exit status {result.returncode}"
    except TimeoutExpired as expired:
        stdout = _text(expired.stdout)
        stderr = _text(expired.stderr)
        ending = f"a timeout after {timeout:g}s"
    outcomes: dict[str, ProbeOutcome] = {}
    for line in stdout.splitlines():
        if line.startswith(_RESULT_PREFIX):
            data = json.loads(line[len(_RESULT_PREFIX) :])
            outcomes[data["name"]] = ProbeOutcome(
                name=data["name"], loaded=tuple(data["loaded"]), error=data["error"], shared_run=None
            )
    if len(probes) == 1:
        [name] = probes
        reported = outcomes.get(name)
        if reported is None or ending is not None:
            when = "before the probe finished" if reported is None else "after the probe finished"
            failure = f"The interpreter ended ({ending or 'exit status 0'}) {when}.\n{stderr[-4000:]}"
            outcomes[name] = ProbeOutcome(
                name=name,
                loaded=reported.loaded if reported else (),
                error="\n".join(filter(None, [reported.error if reported else None, failure])),
                shared_run=None,
            )
    return outcomes, ending


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""
