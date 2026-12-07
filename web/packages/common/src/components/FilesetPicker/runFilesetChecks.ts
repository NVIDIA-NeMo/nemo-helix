// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetCheckState,
  FilesetValidationCheck,
  FilesetValidationContext,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';

const unmetState = (check: FilesetValidationCheck): FilesetCheckState =>
  check.optional ? 'optional-not-met' : 'failed';

/** An unmet optional check counts as passed, so it must not hold back the checks that depend on it. */
const isSatisfied = (state: FilesetCheckState): boolean =>
  state === 'passed' || state === 'optional-not-met';

const findCyclicIds = (byId: ReadonlyMap<string, FilesetValidationCheck>): Set<string> => {
  const cyclic = new Set<string>();
  for (const start of byId.keys()) {
    const seen = new Set<string>();
    const pending = [...(byId.get(start)?.dependsOn ?? [])];
    for (let id = pending.pop(); id !== undefined; id = pending.pop()) {
      if (id === start) {
        cyclic.add(start);
        break;
      }
      if (!seen.has(id)) {
        seen.add(id);
        pending.push(...(byId.get(id)?.dependsOn ?? []));
      }
    }
  }
  return cyclic;
};

/**
 * Runs every applicable check and resolves once all have finished, so results can be shown together.
 *
 * A check is left `not-checked` (and never run) when it needs a file (file scope or a `column`) and
 * none is chosen, when a dependency neither passed nor was an unmet optional check, or when its
 * `dependsOn` names an unknown id or forms a cycle. A check whose `column` has no source column
 * mapped is not run either, and is `needs-mapping`.
 */
export const runFilesetChecks = (
  checks: readonly FilesetValidationCheck[],
  context: FilesetValidationContext
): Promise<FilesetCheckState[]> => {
  const byId = new Map(checks.map((check) => [check.id, check]));
  // Found up front, so no check ever waits on a pending promise that is waiting on it.
  const cyclicIds = findCyclicIds(byId);
  const memo = new Map<string, Promise<FilesetCheckState>>();

  const resolve = (check: FilesetValidationCheck): Promise<FilesetCheckState> => {
    const cached = memo.get(check.id);
    if (cached) {
      return cached;
    }
    const result = (async (): Promise<FilesetCheckState> => {
      if (
        cyclicIds.has(check.id) ||
        ((check.scope === 'file' || check.column !== undefined) && !context.file)
      ) {
        return 'not-checked';
      }
      for (const dependencyId of check.dependsOn ?? []) {
        const dependency = byId.get(dependencyId);
        if (!dependency || !isSatisfied(await resolve(dependency))) {
          return 'not-checked';
        }
      }
      if (check.column !== undefined && context.resolveColumn(check.column) === undefined) {
        return 'needs-mapping';
      }
      if (context.signal.aborted) {
        return 'not-checked';
      }
      try {
        return (await check.run(context)) ? 'passed' : unmetState(check);
      } catch {
        return unmetState(check);
      }
    })();
    memo.set(check.id, result);
    return result;
  };

  return Promise.all(checks.map((check) => resolve(check)));
};
