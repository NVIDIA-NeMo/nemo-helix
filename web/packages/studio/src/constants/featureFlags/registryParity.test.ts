// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A feature flag is only controllable in a deployed Studio if `env_mappings.py`
 * declares it: that table is what the Studio service resolves into the runtime
 * config it writes into index.html.
 *
 * A missing row is silent — the flag still compiles and reads as its code default.
 * The only symptom is that `studio.feature_flags.<key>` does nothing in a deployed
 * Studio. This test turns that into a failure at the point the flag is added.
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(THIS_DIR, '../../../../../..');

const read = (relativePath: string) => fs.readFileSync(path.join(REPO_ROOT, relativePath), 'utf-8');

const sorted = (values: Iterable<string>) => [...new Set(values)].sort();

const matches = (source: string, pattern: RegExp) =>
  sorted([...source.matchAll(pattern)].map((match) => match[1]));

/** Env vars named inside the `flagDefinitions` object, ignoring the how-to comments above it. */
const flagDefinitionEnvVars = (): string[] => {
  const source = read('web/packages/studio/src/constants/featureFlags/featureFlags.ts');
  const block = /export const flagDefinitions = \{([\s\S]*?)\n\} as const;/.exec(source);
  if (!block) {
    throw new Error('Could not locate the flagDefinitions object in featureFlags.ts');
  }
  return matches(block[1], /'(VITE_FF_[A-Z0-9_]+)'/g);
};

const envMappingEnvVars = (): string[] =>
  matches(read('services/studio/src/nhx/studio/env_mappings.py'), /key="(VITE_FF_[A-Z0-9_]+)"/g);

describe('feature flag registry parity', () => {
  it('declares every flag in env_mappings.py so platform config reaches the runtime config', () => {
    expect(envMappingEnvVars()).toEqual(flagDefinitionEnvVars());
  });
});
