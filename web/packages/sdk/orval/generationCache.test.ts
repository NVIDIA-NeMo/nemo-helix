// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import fs from 'fs';
import os from 'os';
import path from 'path';

import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import {
  assertDistinctServicePaths,
  clearServiceOutput,
  hasOutput,
  listGeneratorSources,
  markServiceFresh,
  planGeneration,
  SENTINEL,
  type ServiceExpectation,
} from './generationCache';

let generated: string;

const OUTPUTS = ['index.ts', 'schema'];
const expect1 = (hash: string): ServiceExpectation => ({ hash, outputs: OUTPUTS });

const writeService = (servicePath: string, hash?: string) => {
  fs.mkdirSync(path.join(generated, servicePath, 'schema'), { recursive: true });
  fs.writeFileSync(path.join(generated, servicePath, 'index.ts'), 'export {};');
  fs.writeFileSync(path.join(generated, servicePath, 'schema', 'model.ts'), 'export {};');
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

    expect(planGeneration(generated, { platform: expect1('a'), agents: expect1('b') })).toEqual({
      stale: ['platform', 'agents'],
      orphaned: [],
    });
  });

  it('regenerates only the services whose inputs changed', () => {
    writeService('platform', 'a');
    writeService('agents', 'old');

    expect(
      planGeneration(generated, { platform: expect1('a'), agents: expect1('b') }).stale
    ).toEqual(['agents']);
  });

  it('regenerates a service built before per-service hashes existed', () => {
    writeService('platform');

    expect(planGeneration(generated, { platform: expect1('a') }).stale).toEqual(['platform']);
  });

  it('regenerates a service whose output is gone but whose sentinel remains', () => {
    markServiceFresh(generated, 'platform', 'a');

    expect(planGeneration(generated, { platform: expect1('a') }).stale).toEqual(['platform']);
  });

  it('regenerates a service whose fetcher is missing', () => {
    writeService('platform', 'a');
    fs.rmSync(path.join(generated, 'fetchers', 'platform.ts'));

    expect(planGeneration(generated, { platform: expect1('a') }).stale).toEqual(['platform']);
  });

  it('regenerates a service missing one of its expected outputs', () => {
    writeService('platform', 'a');
    fs.rmSync(path.join(generated, 'platform', 'schema'), { recursive: true });

    expect(planGeneration(generated, { platform: expect1('a') }).stale).toEqual(['platform']);
  });

  it('regenerates a service whose expected output directory is empty', () => {
    writeService('platform', 'a');
    fs.mkdirSync(path.join(generated, 'platform', 'zod'));

    const expected = { platform: { hash: 'a', outputs: [...OUTPUTS, 'zod'] } };

    expect(planGeneration(generated, expected).stale).toEqual(['platform']);
  });

  it('regenerates everything when forced', () => {
    writeService('platform', 'a');

    expect(planGeneration(generated, { platform: expect1('a') }, true).stale).toEqual(['platform']);
  });

  it('reports service output that no configured service owns', () => {
    writeService('platform', 'a');
    writeService('retired', 'z');
    fs.mkdirSync(path.join(generated, 'capabilities'));

    expect(planGeneration(generated, { platform: expect1('a') }).orphaned).toEqual(['retired']);
  });

  it('reports unconfigured output written before per-service hashes existed', () => {
    writeService('platform', 'a');
    writeService('insights');
    for (const shared of ['capabilities', 'schema-extensions']) {
      fs.mkdirSync(path.join(generated, shared));
    }

    expect(planGeneration(generated, { platform: expect1('a') }).orphaned).toEqual(['insights']);
  });

  it('reports a fetcher that no configured service owns', () => {
    writeService('platform', 'a');
    fs.writeFileSync(path.join(generated, 'fetchers', 'insights.ts'), 'export {};');

    expect(planGeneration(generated, { platform: expect1('a') }).orphaned).toEqual(['insights']);
  });
});

describe('assertDistinctServicePaths', () => {
  it('accepts distinct service paths', () => {
    expect(() => assertDistinctServicePaths(['platform', 'agents'])).not.toThrow();
  });

  it('rejects two services writing to the same path', () => {
    expect(() => assertDistinctServicePaths(['platform', 'agents', 'platform'])).toThrow(
      /platform/
    );
  });

  it('rejects a service path that collides with shared output', () => {
    expect(() => assertDistinctServicePaths(['fetchers'])).toThrow(/fetchers/);
  });
});

describe('hasOutput', () => {
  it('is true for a file or a non-empty directory only', () => {
    fs.writeFileSync(path.join(generated, 'file.ts'), '');
    fs.mkdirSync(path.join(generated, 'empty'));
    fs.mkdirSync(path.join(generated, 'full'));
    fs.writeFileSync(path.join(generated, 'full', 'a.ts'), '');

    expect(hasOutput(path.join(generated, 'file.ts'))).toBe(true);
    expect(hasOutput(path.join(generated, 'full'))).toBe(true);
    expect(hasOutput(path.join(generated, 'empty'))).toBe(false);
    expect(hasOutput(path.join(generated, 'missing'))).toBe(false);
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
      'web/packages/sdk/tsconfig.json',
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
