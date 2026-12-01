// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetCheckState,
  FilesetValidationCheck,
  FilesetValidationContext,
} from '@nemo/common/src/components/FilesetPicker/validationTypes';

const unmetState = (check: FilesetValidationCheck): FilesetCheckState =>
  check.optional ? 'optional-not-met' : 'failed';

/**
 * Runs every applicable check and resolves once all have finished, so results can be shown together.
 *
 * A check is left `not-checked` (and never run) when it needs a file and none is chosen, when a
 * dependency did not pass, or when its `dependsOn` names an unknown id or forms a cycle.
 */
export const runFilesetChecks = (
  checks: readonly FilesetValidationCheck[],
  context: FilesetValidationContext
): Promise<FilesetCheckState[]> => {
  const byId = new Map(checks.map((check) => [check.id, check]));
  const memo = new Map<string, Promise<FilesetCheckState>>();

  const resolve = (
    check: FilesetValidationCheck,
    trail: readonly string[]
  ): Promise<FilesetCheckState> => {
    const cached = memo.get(check.id);
    if (cached) {
      return cached;
    }
    const result = (async (): Promise<FilesetCheckState> => {
      if (check.scope === 'file' && !context.file) {
        return 'not-checked';
      }
      for (const dependencyId of check.dependsOn ?? []) {
        const dependency = byId.get(dependencyId);
        if (!dependency || trail.includes(dependencyId) || dependencyId === check.id) {
          return 'not-checked';
        }
        if ((await resolve(dependency, [...trail, check.id])) !== 'passed') {
          return 'not-checked';
        }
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

  return Promise.all(checks.map((check) => resolve(check, [])));
};
