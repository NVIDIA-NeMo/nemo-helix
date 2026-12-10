// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import fs from 'fs';
import os from 'os';
import path from 'path';

import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import {
  clearServiceOutput,
  listGeneratorSources,
  markServiceFresh,
  planGeneration,
  SENTINEL,
} from './generationCache';

let generated: string;

const writeService = (servicePath: string, hash?: string) => {
  fs.mkdirSync(path.join(generated, servicePath), { recursive: true });
  fs.writeFileSync(path.join(generated, servicePath, 'api.ts'), 'export {};');
  fs.mkdirSync(path.join(generated, 'fetchers'), { recursive: true });
  fs.writeFileSync(path.join(generated, 'fetchers', `${servicePath}.ts`), 'export {};');
  if (hash) {
    markServiceFresh(generated, servicePath, hash);
  }
};

beforeEach(() => {
  generated = fs.mkdtempSync(path.join(os.tmpdir(), 'sdk-generated-'));
});

afterEach(() => {
  fs.rmSync(generated, { recursive: true, force: true });
});

describe('planGeneration', () => {
  it('regenerates every service when nothing was generated', () => {
    fs.rmSync(generated, { recursive: true });

    expect(planGeneration(generated, { platform: 'a', agents: 'b' })).toEqual({
      stale: ['platform', 'agents'],
      orphaned: [],
    });
  });

  it('regenerates only the services whose inputs changed', () => {
    writeService('platform', 'a');
    writeService('agents', 'old');

    expect(planGeneration(generated, { platform: 'a', agents: 'b' }).stale).toEqual(['agents']);
  });

  it('regenerates a service built before per-service hashes existed', () => {
    writeService('platform');

    expect(planGeneration(generated, { platform: 'a' }).stale).toEqual(['platform']);
  });

  it('regenerates a service whose output is gone but whose sentinel remains', () => {
    markServiceFresh(generated, 'platform', 'a');

    expect(planGeneration(generated, { platform: 'a' }).stale).toEqual(['platform']);
  });

  it('regenerates a service whose fetcher is missing', () => {
    writeService('platform', 'a');
    fs.rmSync(path.join(generated, 'fetchers', 'platform.ts'));

    expect(planGeneration(generated, { platform: 'a' }).stale).toEqual(['platform']);
  });

  it('regenerates everything when forced', () => {
    writeService('platform', 'a');

    expect(planGeneration(generated, { platform: 'a' }, true).stale).toEqual(['platform']);
  });

  it('reports service output that no configured service owns', () => {
    writeService('platform', 'a');
    writeService('retired', 'z');
    fs.mkdirSync(path.join(generated, 'capabilities'));

    expect(planGeneration(generated, { platform: 'a' }).orphaned).toEqual(['retired']);
  });
});

describe('listGeneratorSources', () => {
  it('lists every generator input, including nested orval files, and no tests', () => {
    const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'sdk-repo-'));
    const sdk = path.join(repo, 'web', 'packages', 'sdk');
    const files = [
      '.nvmrc',
      'web/pnpm-lock.yaml',
      'web/.prettierrc.js',
      'web/packages/sdk/orval.config.ts',
      'web/packages/sdk/generateAll.ts',
      'web/packages/sdk/package.json',
      'web/packages/sdk/src/capabilities/types.ts',
      'web/packages/sdk/src/utils/streamFetch.ts',
      'web/packages/sdk/orval/generate.ts',
      'web/packages/sdk/orval/generate.test.ts',
      'web/packages/sdk/orval/templates/customFetcherTemplate.ts',
      'web/packages/sdk/orval/templates/customFetcherTemplate.test.ts',
    ];
    for (const file of files) {
      fs.mkdirSync(path.dirname(path.join(repo, file)), { recursive: true });
      fs.writeFileSync(path.join(repo, file), file);
    }

    try {
      const listed = listGeneratorSources(sdk).map((file) => path.relative(repo, file));

      expect(listed).toEqual(files.filter((file) => !file.endsWith('.test.ts')).sort());
    } finally {
      fs.rmSync(repo, { recursive: true, force: true });
    }
  });
});

describe('clearServiceOutput', () => {
  it('removes the service directory and its fetcher only', () => {
    writeService('platform', 'a');
    writeService('agents', 'b');

    clearServiceOutput(generated, 'platform');

    expect(fs.existsSync(path.join(generated, 'platform'))).toBe(false);
    expect(fs.existsSync(path.join(generated, 'fetchers', 'platform.ts'))).toBe(false);
    expect(fs.readFileSync(path.join(generated, 'agents', SENTINEL), 'utf8')).toBe('b');
    expect(fs.existsSync(path.join(generated, 'fetchers', 'agents.ts'))).toBe(true);
  });
});
