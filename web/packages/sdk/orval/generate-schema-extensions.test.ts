// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import fs from 'fs';
import os from 'os';
import path from 'path';

import { describe, expect, it } from 'vitest';
import {
  COMPLETE_MARKER,
  collectSchemaExtension,
  SCHEMA_EXTENSIONS,
  writeModules,
} from './generate-schema-extensions';

const KEY = 'x-learning-rate-defaults';
const extension = SCHEMA_EXTENSIONS[KEY];
const rules = [{ when: { 'training.finetuning_type': 'lora' }, value: 1e-4 }];

const specWith = (schemas: Record<string, unknown>) => ({ components: { schemas } });

describe('collectSchemaExtension', () => {
  it('collects the schemas that carry the key and ignores the rest', () => {
    const spec = specWith({ Tagged: { type: 'object', [KEY]: rules }, Plain: { type: 'object' } });

    expect(collectSchemaExtension(spec, KEY, extension)).toEqual({ Tagged: rules });
  });

  it('returns nothing for a spec without component schemas', () => {
    expect(collectSchemaExtension({ paths: {} }, KEY, extension)).toEqual({});
  });

  it('throws on a malformed rule', () => {
    const spec = specWith({ Tagged: { [KEY]: [{ when: {}, value: 'fast' }] } });

    expect(() => collectSchemaExtension(spec, KEY, extension)).toThrow(
      `Tagged.${KEY} must be a list of {when, value} rules`
    );
  });
});

describe('x-learning-rate-defaults validator', () => {
  it('rejects a non-string `when` value', () => {
    expect(extension.validate([{ when: { 'lora.rank': 8 }, value: 1e-4 }])).toBe(false);
  });

  it('accepts well-formed rules', () => {
    expect(extension.validate(rules)).toBe(true);
  });
});

describe('writeModules', () => {
  const withDir = (run: (dir: string) => void) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sdk-extensions-'));
    try {
      run(dir);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };

  it('writes every module and then marks the directory complete', () => {
    withDir((dir) => {
      writeModules(dir, { 'a.ts': 'a', 'b.ts': 'b' }, true);

      expect(fs.readdirSync(dir).sort()).toEqual([COMPLETE_MARKER, 'a.ts', 'b.ts']);
      expect(fs.readFileSync(path.join(dir, 'b.ts'), 'utf8')).toBe('b');
    });
  });

  it('leaves the directory incomplete when a write fails partway', () => {
    withDir((dir) => {
      writeModules(dir, { 'a.ts': 'a' }, true);
      fs.mkdirSync(path.join(dir, 'b.ts', 'blocker'), { recursive: true });

      expect(() => writeModules(dir, { 'a.ts': 'a2', 'b.ts': 'b' }, true)).toThrow();
      expect(fs.existsSync(path.join(dir, COMPLETE_MARKER))).toBe(false);
    });
  });

  it('does not mark a subset of services complete', () => {
    withDir((dir) => {
      writeModules(dir, { 'a.ts': 'a' }, false);

      expect(fs.readdirSync(dir)).toEqual(['a.ts']);
    });
  });
});
