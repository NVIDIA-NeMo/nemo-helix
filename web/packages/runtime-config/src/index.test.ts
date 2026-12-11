// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  RUNTIME_CONFIG_ELEMENT_ID,
  parseRuntimeConfig,
  readAllEnv,
  readBaseUrl,
  readEnv,
  readMode,
  readPageEnv,
  resetRuntimeConfig,
  setRuntimeConfig,
} from '@nemo/runtime-config';

// The SDK's tests run in Node, so stand in a minimal `document` holding the
// element the Studio service writes.
const page = { text: undefined as string | undefined };

const writeRuntimeConfig = (text: string) => {
  page.text = text;
};

beforeEach(() => {
  page.text = undefined;
  vi.stubGlobal('document', {
    getElementById: (id: string) =>
      id === RUNTIME_CONFIG_ELEMENT_ID && page.text !== undefined
        ? { textContent: page.text }
        : null,
  });
});

afterEach(() => {
  resetRuntimeConfig();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('parseRuntimeConfig', () => {
  it('keeps string values', () => {
    expect(parseRuntimeConfig('{"VITE_A":"1","VITE_B":""}')).toEqual({ VITE_A: '1', VITE_B: '' });
  });

  it('drops values that are not strings', () => {
    expect(parseRuntimeConfig('{"VITE_A":true,"VITE_B":"ok"}')).toEqual({ VITE_B: 'ok' });
  });

  it.each([null, undefined, '', '[]', '"text"', 'null'])('treats %j as empty', (text) => {
    expect(parseRuntimeConfig(text)).toEqual({});
  });

  it('warns about and ignores malformed JSON', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(parseRuntimeConfig('{oops')).toEqual({});
    expect(warn).toHaveBeenCalledOnce();
    warn.mockRestore();
  });
});

describe('readEnv', () => {
  it('reads the build env when the page has no runtime config', () => {
    vi.stubEnv('VITE_TEST_SETTING', 'from-build');
    expect(readEnv('VITE_TEST_SETTING')).toBe('from-build');
  });

  it('prefers the runtime config over the build env', () => {
    vi.stubEnv('VITE_TEST_SETTING', 'from-build');
    writeRuntimeConfig('{"VITE_TEST_SETTING":"from-server"}');
    expect(readEnv('VITE_TEST_SETTING')).toBe('from-server');
  });

  it('honors an empty runtime value instead of falling back', () => {
    vi.stubEnv('VITE_TEST_SETTING', 'from-build');
    writeRuntimeConfig('{"VITE_TEST_SETTING":""}');
    expect(readEnv('VITE_TEST_SETTING')).toBe('');
  });

  it('reads the page once', () => {
    writeRuntimeConfig('{"VITE_TEST_SETTING":"first"}');
    expect(readEnv('VITE_TEST_SETTING')).toBe('first');
    writeRuntimeConfig('{"VITE_TEST_SETTING":"second"}');
    expect(readEnv('VITE_TEST_SETTING')).toBe('first');
  });
});

describe('readPageEnv', () => {
  it('uses the page setting even when worker settings have been installed', () => {
    vi.stubEnv('VITE_PLATFORM_BASE_URL', 'https://build.example.test');
    writeRuntimeConfig('{"VITE_PLATFORM_BASE_URL":"https://page.example.test"}');
    setRuntimeConfig({ VITE_PLATFORM_BASE_URL: 'https://worker.example.test' });

    expect(readPageEnv('VITE_PLATFORM_BASE_URL')).toBe('https://page.example.test');
    expect(readEnv('VITE_PLATFORM_BASE_URL')).toBe('https://worker.example.test');
  });

  it('uses the build setting when the page does not provide one', () => {
    vi.stubEnv('VITE_PLATFORM_BASE_URL', 'https://build.example.test');
    setRuntimeConfig({ VITE_PLATFORM_BASE_URL: 'https://worker.example.test' });

    expect(readPageEnv('VITE_PLATFORM_BASE_URL')).toBe('https://build.example.test');
  });
});

describe('readBaseUrl', () => {
  it("returns the build's base path, ignoring the runtime config", () => {
    vi.stubEnv('BASE_URL', '/studio/');
    writeRuntimeConfig('{"BASE_URL":"/elsewhere/"}');
    expect(readBaseUrl()).toBe('/studio/');
  });
});

describe('readMode', () => {
  it("returns the build's mode, ignoring the runtime config", () => {
    writeRuntimeConfig('{"MODE":"production"}');
    expect(readMode()).toBe('test');
  });
});

describe('readAllEnv', () => {
  it('layers the runtime config over the build env', () => {
    vi.stubEnv('VITE_TEST_KEPT', 'build');
    vi.stubEnv('VITE_TEST_OVERRIDDEN', 'build');
    writeRuntimeConfig('{"VITE_TEST_OVERRIDDEN":"server","VITE_TEST_ADDED":"server"}');
    expect(readAllEnv()).toMatchObject({
      VITE_TEST_KEPT: 'build',
      VITE_TEST_OVERRIDDEN: 'server',
      VITE_TEST_ADDED: 'server',
    });
  });
});

describe('outside a browser', () => {
  it('falls back to the build env when there is no document', () => {
    vi.stubGlobal('document', undefined);
    vi.stubEnv('VITE_TEST_SETTING', 'from-build');
    expect(readEnv('VITE_TEST_SETTING')).toBe('from-build');
  });
});

describe('setRuntimeConfig', () => {
  it('lets a web worker install the settings it was handed', () => {
    vi.stubGlobal('document', undefined);
    vi.stubEnv('VITE_TEST_SETTING', 'from-build');
    setRuntimeConfig({ VITE_TEST_SETTING: 'from-page' });
    expect(readEnv('VITE_TEST_SETTING')).toBe('from-page');
  });

  it('copies the settings rather than keeping the caller object', () => {
    const settings = { VITE_TEST_SETTING: 'first' };
    setRuntimeConfig(settings);
    settings.VITE_TEST_SETTING = 'second';
    expect(readEnv('VITE_TEST_SETTING')).toBe('first');
  });
});

describe('element id parity', () => {
  it('matches the id the Studio service writes', () => {
    // If the two drift apart, every deployed setting is silently lost: auth off,
    // default flags, same-origin API. Unit tests on each side would still pass.
    const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
    const staticFiles = fs.readFileSync(
      path.join(repoRoot, 'services/studio/src/nhx/studio/static_files.py'),
      'utf-8'
    );
    const serverId = /^RUNTIME_CONFIG_ELEMENT_ID = "([^"]+)"$/m.exec(staticFiles)?.[1];
    expect(serverId).toBe(RUNTIME_CONFIG_ELEMENT_ID);
  });
});
