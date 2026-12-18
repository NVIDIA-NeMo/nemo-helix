#!/usr/bin/env -S uv run --script
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "snowballstemmer>=3,<4"]
# ///
"""Run four-mode invocation tests for NeMo skills.

Each skill ships a `tests.json` next to its `SKILL.md` with four test types:
- explicit: user names the skill; should fire
- implicit: user states the intent; should fire
- contextual: request with surrounding situation; should route to its stated skill
- negative-control: unrelated topic; should NOT fire

This offline smoke test uses keyword overlap against only skill names and descriptions.
It does not invoke a model or execute a skill.

Exit codes:
    0  all tests pass
    1  one or more tests fail
    2  internal error (missing files, malformed JSON, etc.)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import snowballstemmer
import yaml

SKILL_GLOBS = [
    "skills/*/SKILL.md",
    "packages/nemo_helix_ext/src/nemo_helix_ext/skills/*/SKILL.md",
    ".agents/skills/*/SKILL.md",
    "plugins/*/src/*/skills/*/SKILL.md",
    "packages/*/src/*/.agents/skills/*/SKILL.md",
]

FRONTMATTER = re.compile(r"^---\n(.*?)\n---", re.DOTALL)
WORD = re.compile(r"[a-z0-9]+")
STOP = frozenset(
    "a an the of to with use when and or from this that as for it its in on at into is are be was "
    "me my i we our you your how do can could what which want have has would should".split()
)
_stem = lru_cache(maxsize=8192)(snowballstemmer.stemmer("english").stemWord)


def terms(text: str) -> list[str]:
    return [_stem(w) for w in WORD.findall(text.lower()) if w not in STOP]


@dataclass
class Skill:
    name: str
    path: Path
    description: str


def parse_skill(path: Path) -> Skill | None:
    text = path.read_text()
    m = FRONTMATTER.search(text)
    if not m:
        return None
    try:
        fields = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as exc:
        print(f"WARNING: malformed frontmatter in {path}: {exc}", file=sys.stderr)
        return None
    if not isinstance(fields, dict):
        return None
    name = fields.get("name") or path.parent.name
    description = fields.get("description") or ""
    return Skill(name=name, path=path, description=description)


def find_skills(root: Path) -> list[Skill]:
    skills: list[Skill] = []
    seen: set[Path] = set()
    for pattern in SKILL_GLOBS:
        for p in sorted(root.glob(pattern)):
            # Some plugin skill directories link to the top-level skills bundle.
            path = p.resolve()
            if path in seen:
                continue
            seen.add(path)
            skill = parse_skill(p)
            if skill:
                skills.append(skill)
    return skills


class Selector:
    """Rank discovery metadata, not fixture examples or SKILL.md bodies."""

    def __init__(self, skills: list[Skill]):
        self.skills = skills
        self.documents = [Counter(terms(f"{s.name} {s.description}")) for s in skills]
        counts: Counter[str] = Counter()
        for doc in self.documents:
            counts.update(doc.keys())
        self.idf = {t: math.log1p((len(skills) - df + 0.5) / (df + 0.5)) for t, df in counts.items()}
        self.mean_length = sum(d.total() for d in self.documents) / max(len(skills), 1) or 1
        self.by_name = {s.name.lower(): s for s in skills}

    def select(self, prompt: str) -> Skill | None:
        # Only treat an invocation at the start as explicit. A sibling's name
        # in a comparison or a negative request isn't a command to run it.
        invocation = re.match(
            r"(?:please\s+)?(?:(?:use|run|invoke|start)\s+(?:the\s+)?)?[/\$]?([\w-]+)", prompt.strip(), re.I
        )
        if invocation and (explicit := self.by_name.get(invocation[1].lower())):
            return explicit

        # BM25: a rare product or API name is more informative than 'agent',
        # and a long description shouldn't win simply by containing more words.
        query = set(terms(prompt))
        best = None
        best_score = 0.0
        for skill, doc in zip(self.skills, self.documents, strict=True):
            norm = 1.2 * (0.25 + 0.75 * doc.total() / self.mean_length)
            score = sum(self.idf[t] * doc[t] / (doc[t] + norm) for t in sorted(query & doc.keys()))
            if score > best_score:
                best, best_score = skill, score
            elif score == best_score:
                best = None
        return best


def run_tests(skill_dir: Path, selector: Selector) -> tuple[int, int, list[str]]:
    tests_file = skill_dir / "tests.json"
    if not tests_file.exists():
        return 0, 0, [f"NO TESTS: {skill_dir}"]
    try:
        data = json.loads(tests_file.read_text())
    except json.JSONDecodeError as exc:
        return 0, 0, [f"MALFORMED tests.json in {skill_dir}: {exc}"]
    passed = 0
    failed: list[str] = []
    for t in data.get("tests", []):
        match = selector.select(t["prompt"])
        match_name = match.name if match else None
        expected = t.get("expected_skill")
        alternatives = t.get("also_accept", [])
        if (
            not isinstance(alternatives, list)
            or any(not isinstance(name, str) or name not in selector.by_name for name in alternatives)
            or ("also_accept" in t and (not expected or "expected_skill_not" in t))
        ):
            failed.append(f"  [{t['type']}] invalid `also_accept` for {t['prompt']!r}")
            continue
        if expected:
            accepted = [expected, *alternatives]
            if match_name in accepted:
                passed += 1
            else:
                failed.append(f"  [{t['type']}] expected {' or '.join(accepted)}, got `{match_name}`: {t['prompt']!r}")
        else:
            forbidden = t.get("expected_skill_not")
            if not forbidden:
                failed.append(f"  [{t['type']}] needs `expected_skill` or `expected_skill_not`: {t['prompt']!r}")
                continue
            if match_name != forbidden:
                passed += 1
            else:
                failed.append(f"  [{t['type']}] should NOT fire `{forbidden}`: {t['prompt']!r}")
    return passed, len(failed), failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--format", choices=["human", "github"], default="human")
    args = parser.parse_args()

    skills = find_skills(args.root)
    if not skills:
        print(f"No skills found under {args.root}", file=sys.stderr)
        return 2

    total_pass = 0
    total_fail = 0
    failures_by_skill: dict[str, list[str]] = {}

    selector = Selector(skills)
    for skill in skills:
        passed, failed_count, failures = run_tests(skill.path.parent, selector)
        total_pass += passed
        total_fail += failed_count
        if failures:
            failures_by_skill[skill.name] = failures

    if total_fail == 0:
        print(f"OK: {total_pass} tests passed across {len(skills)} skills.")
        return 0

    if args.format == "github":
        for skill_name, failures in failures_by_skill.items():
            for failure in failures:
                print(f"::error title=skill-test {skill_name}::{failure.strip()}")
    else:
        print(f"FAIL: {total_fail} failures, {total_pass} passes\n")
        for skill_name, failures in failures_by_skill.items():
            print(f"{skill_name}:")
            for failure in failures:
                print(failure)
            print()

    return 1


if __name__ == "__main__":
    sys.exit(main())
