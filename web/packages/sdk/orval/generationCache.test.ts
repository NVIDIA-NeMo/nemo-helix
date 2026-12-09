// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import fs from 'fs';
import os from 'os';
import path from 'path';

import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { clearServiceOutput, markServiceFresh, planGeneration, SENTINEL } from './generationCache';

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
