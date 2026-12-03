// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  useFilesetValidation,
  type UseFilesetValidationOptions,
} from '@nemo/common/src/components/FilesetPicker/useFilesetValidation';
import type { FilesetValidationCheck } from '@nemo/common/src/components/FilesetPicker/validationTypes';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { act, renderHook, waitFor } from '@testing-library/react';

const fileset = (name: string): FilesetOutput =>
  ({ id: `default/${name}`, name, workspace: 'default' }) as FilesetOutput;

const file = (path: string, size = 10): FilesetFileOutput =>
  ({ path, size, file_ref: path, file_url: path }) as FilesetFileOutput;

const deferred = () => {
  let resolve: (value: boolean) => void = () => {};
  const promise = new Promise<boolean>((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const check = (
  id: string,
  run: FilesetValidationCheck['run'] = () => true,
  overrides: Partial<FilesetValidationCheck> = {}
): FilesetValidationCheck => ({
  id,
  rule: `${id} rule`,
  remedy: `${id} remedy`,
  run,
  ...overrides,
});

const states = (result: { current: ReturnType<typeof useFilesetValidation> }) =>
  Object.fromEntries(result.current.results.map((entry) => [entry.check.id, entry.state]));

const setup = (initial: UseFilesetValidationOptions) =>
  renderHook((props: UseFilesetValidationOptions) => useFilesetValidation(props), {
    initialProps: initial,
  });

describe('useFilesetValidation', () => {
  it('lists every check as not checked while nothing is selected', () => {
    const { result } = setup({ checks: [check('a'), check('b')] });

    expect(result.current.status).toBe('idle');
    expect(states(result)).toEqual({ a: 'not-checked', b: 'not-checked' });
    expect(result.current.isValid).toBe(false);
  });

  it('runs nothing and shows nothing as passed or failed while the listing is unloaded', () => {
    const run = vi.fn(() => true);
    const { result } = setup({ checks: [check('a', run)], fileset: fileset('one') });

    expect(run).not.toHaveBeenCalled();
    expect(result.current.status).toBe('idle');
    expect(states(result)).toEqual({ a: 'not-checked' });
    expect(result.current.isValid).toBe(false);
  });

  it('settles every result together once the last check has finished', async () => {
    const slow = deferred();
    const { result } = setup({
      checks: [check('fast'), check('slow', () => slow.promise)],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.status).toBe('checking'));
    // The fast check has finished, but nothing is reported until the slow one does.
    expect(states(result)).toEqual({ fast: 'not-checked', slow: 'not-checked' });

    await act(async () => slow.resolve(true));

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(states(result)).toEqual({ fast: 'passed', slow: 'passed' });
    expect(result.current.isValid).toBe(true);
  });

  it('keeps file-scope checks unchecked until a file is chosen', async () => {
    const run = vi.fn(() => false);
    const checks = [check('listing'), check('content', run, { scope: 'file' })];
    const { result, rerender } = setup({
      checks,
      fileset: fileset('one'),
      files: [file('a.jsonl')],
    });

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(run).not.toHaveBeenCalled();
    expect(states(result)).toEqual({ listing: 'passed', content: 'not-checked' });
    expect(result.current.isValid).toBe(false);

    rerender({ checks, fileset: fileset('one'), files: [file('a.jsonl')], file: file('a.jsonl') });

    await waitFor(() => expect(states(result)).toEqual({ listing: 'passed', content: 'failed' }));
    expect(run).toHaveBeenCalledTimes(1);
  });

  it('skips a check whose dependency did not pass', async () => {
    const content = vi.fn(() => true);
    const { result } = setup({
      checks: [check('exists', () => false), check('content', content, { dependsOn: ['exists'] })],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(content).not.toHaveBeenCalled();
    expect(states(result)).toEqual({ exists: 'failed', content: 'not-checked' });
    expect(result.current.isValid).toBe(false);
  });

  it('runs a check whose optional dependency is unmet, so the optional check never blocks validity', async () => {
    const content = vi.fn(() => true);
    const { result } = setup({
      checks: [
        check('nice', () => false, { optional: true }),
        check('content', content, { dependsOn: ['nice'] }),
        check('broken', () => false),
        check('after-broken', content, { dependsOn: ['broken'] }),
      ],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.status).toBe('settled'));
    // The unmet optional check lets its dependent run; a failed one still holds its dependent back.
    expect(content).toHaveBeenCalledTimes(1);
    expect(states(result)).toEqual({
      nice: 'optional-not-met',
      content: 'passed',
      broken: 'failed',
      'after-broken': 'not-checked',
    });
  });

  it('is valid when the only unmet check is optional and something depends on it', async () => {
    const { result } = setup({
      checks: [
        check('nice', () => false, { optional: true }),
        check('content', () => true, { dependsOn: ['nice'] }),
      ],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(states(result)).toEqual({ nice: 'optional-not-met', content: 'passed' });
  });

  it('settles a dependency cycle as not checked, even when a prerequisite is awaited first', async () => {
    const run = vi.fn(() => true);
    const { result } = setup({
      checks: [
        check('prefix'),
        check('a', run, { dependsOn: ['prefix', 'b'] }),
        check('b', run, { dependsOn: ['a'] }),
        check('independent'),
        check('after-cycle', run, { dependsOn: ['a'] }),
        check('self', run, { dependsOn: ['self'] }),
      ],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(run).not.toHaveBeenCalled();
    expect(states(result)).toEqual({
      prefix: 'passed',
      a: 'not-checked',
      b: 'not-checked',
      independent: 'passed',
      'after-cycle': 'not-checked',
      self: 'not-checked',
    });
    expect(result.current.isValid).toBe(false);
  });

  it('does not let a slow earlier run overwrite a newer selection', async () => {
    const first = deferred();
    const checks = [
      check('a', ({ fileset: picked }) => (picked.name === 'one' ? first.promise : false)),
    ];
    const { result, rerender } = setup({ checks, fileset: fileset('one'), files: [] });
    await waitFor(() => expect(result.current.status).toBe('checking'));

    rerender({ checks, fileset: fileset('two'), files: [] });
    await waitFor(() => expect(states(result)).toEqual({ a: 'failed' }));

    await act(async () => first.resolve(true));

    expect(states(result)).toEqual({ a: 'failed' });
    expect(result.current.isValid).toBe(false);
  });

  it('discards results when the selection is cleared', async () => {
    const checks = [check('a')];
    const { result, rerender } = setup({ checks, fileset: fileset('one'), files: [] });
    await waitFor(() => expect(result.current.isValid).toBe(true));

    rerender({ checks });

    await waitFor(() => expect(result.current.status).toBe('idle'));
    expect(states(result)).toEqual({ a: 'not-checked' });
    expect(result.current.isValid).toBe(false);
  });

  it('is invalid for a selection whose results belong to an earlier one', async () => {
    const checks = [check('a')];
    const { result, rerender } = setup({ checks, fileset: fileset('one'), files: [] });
    await waitFor(() => expect(result.current.isValid).toBe(true));

    rerender({ checks, fileset: fileset('two'), files: [] });

    expect(result.current.isValid).toBe(false);
    expect(result.current.status).toBe('checking');

    // Let the run finish so its state update doesn't land after the test.
    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(result.current.isValid).toBe(true);
  });

  it('counts an unmet optional check as informational and still valid', async () => {
    const { result } = setup({
      checks: [check('required'), check('nice', () => false, { optional: true })],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(states(result)).toEqual({ required: 'passed', nice: 'optional-not-met' });
    expect(result.current.isValid).toBe(true);
  });

  it('treats a check that throws as not met', async () => {
    const { result } = setup({
      checks: [
        check('boom', () => {
          throw new Error('nope');
        }),
      ],
      fileset: fileset('one'),
      files: [],
    });

    await waitFor(() => expect(states(result)).toEqual({ boom: 'failed' }));
    expect(result.current.isValid).toBe(false);
  });

  it('is valid as soon as a fileset is selected when the form has no checks', async () => {
    const { result } = setup({ checks: [], fileset: fileset('one'), files: [] });

    // Valid on the first render, without waiting for a run.
    expect(result.current.isValid).toBe(true);

    await waitFor(() => expect(result.current.status).toBe('settled'));
    expect(result.current.isValid).toBe(true);
  });

  it('keeps results and does not rerun while uploading, then rechecks once', async () => {
    const run = vi.fn(() => true);
    const checks = [check('a', run)];
    const { result, rerender } = setup({
      checks,
      fileset: fileset('one'),
      files: [file('a.jsonl')],
    });
    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(run).toHaveBeenCalledTimes(1);

    rerender({ checks, fileset: fileset('one'), files: [file('a.jsonl')], uploading: true });
    rerender({
      checks,
      fileset: fileset('one'),
      files: [file('a.jsonl'), file('b.jsonl')],
      uploading: true,
    });

    expect(run).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe('settled');
    expect(states(result)).toEqual({ a: 'passed' });
    expect(result.current.isValid).toBe(false);

    rerender({
      checks,
      fileset: fileset('one'),
      files: [file('a.jsonl'), file('b.jsonl')],
      uploading: false,
    });

    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(run).toHaveBeenCalledTimes(2);
  });

  it('rechecks once when an upload ends even if no path or size changed', async () => {
    const run = vi.fn(() => true);
    const checks = [check('a', run)];
    const files = [file('a.jsonl')];
    const { result, rerender } = setup({ checks, fileset: fileset('one'), files });
    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(run).toHaveBeenCalledTimes(1);

    rerender({ checks, fileset: fileset('one'), files, uploading: true });
    expect(result.current.isValid).toBe(false);

    // Same path and size as before, so only the end of the upload says the content may differ.
    rerender({ checks, fileset: fileset('one'), files: [file('a.jsonl')], uploading: false });

    // The earlier pass must not be reported as current while the recheck runs.
    expect(result.current.isValid).toBe(false);
    expect(result.current.status).toBe('checking');
    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(run).toHaveBeenCalledTimes(2);
  });

  it('shares one content read between checks in a run', async () => {
    const readSample = vi.fn(async () => 'sample');
    const read = ({
      readSample: read,
      file: chosen,
    }: Parameters<FilesetValidationCheck['run']>[0]) =>
      read(chosen?.path ?? '').then((text) => text === 'sample');
    const { result } = setup({
      checks: [check('x', read, { scope: 'file' }), check('y', read, { scope: 'file' })],
      fileset: fileset('one'),
      files: [file('a.jsonl')],
      file: file('a.jsonl'),
      readSample,
    });

    await waitFor(() => expect(result.current.isValid).toBe(true));
    expect(readSample).toHaveBeenCalledTimes(1);
  });

  describe('field mapping', () => {
    const chosen = file('a.jsonl');
    const base = { fileset: fileset('one'), files: [chosen], file: chosen };
    const rows = [{ prompt: 'a' }];

    it('does not run a column check, and blocks validity, while no source column resolves', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({
        ...base,
        checks: [check('input-col', run, { column: 'input' })],
        rows,
      });

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(run).not.toHaveBeenCalled();
      expect(states(result)).toEqual({ 'input-col': 'needs-mapping' });
      expect(result.current.isValid).toBe(false);
    });

    it('treats a column named like an Object.prototype member as unmapped', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({
        ...base,
        checks: [check('ctor-col', run, { column: 'constructor' })],
        rows,
        mapping: {},
      });

      await waitFor(() => expect(states(result)).toEqual({ 'ctor-col': 'needs-mapping' }));
      expect(run).not.toHaveBeenCalled();
    });

    it('runs a column check once the mapping resolves it, handing the check the rows and resolver', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({
        ...base,
        checks: [check('input-col', run, { column: 'input' })],
        rows,
        mapping: { input: 'prompt' },
      });

      await waitFor(() => expect(result.current.isValid).toBe(true));
      expect(run).toHaveBeenCalledTimes(1);
      const context = run.mock.calls[0]?.[0];
      expect(context.resolveColumn('input')).toBe('prompt');
      expect(context.resolveColumn('reference')).toBeUndefined();
      expect(context.rows).toBe(rows);
      expect(states(result)).toEqual({ 'input-col': 'passed' });
    });

    it('fails a mapped column check that does not hold', async () => {
      const { result } = setup({
        ...base,
        checks: [check('input-col', () => false, { column: 'input' })],
        rows,
        mapping: { input: 'prompt' },
      });

      await waitFor(() => expect(states(result)).toEqual({ 'input-col': 'failed' }));
      expect(result.current.isValid).toBe(false);
    });

    it('marks only the unmapped column check as needing mapping', async () => {
      const { result } = setup({
        ...base,
        checks: [
          check('input-col', () => true, { column: 'input' }),
          check('reference-col', () => true, { column: 'reference' }),
        ],
        rows,
        mapping: { input: 'prompt' },
      });

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(states(result)).toEqual({ 'input-col': 'passed', 'reference-col': 'needs-mapping' });
      expect(result.current.isValid).toBe(false);
    });

    it('reruns when the mapping changes and sees the new mapping', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const checks = [
        check('input-col', run, { column: 'input' }),
        check('reference-col', run, { column: 'reference' }),
      ];
      const { result, rerender } = setup({ ...base, checks, rows, mapping: { input: 'prompt' } });
      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(states(result)).toEqual({ 'input-col': 'passed', 'reference-col': 'needs-mapping' });
      expect(run).toHaveBeenCalledTimes(1);

      rerender({ ...base, checks, rows, mapping: { input: 'prompt', reference: 'completion' } });

      await waitFor(() =>
        expect(states(result)).toEqual({ 'input-col': 'passed', 'reference-col': 'passed' })
      );
      expect(run).toHaveBeenCalledTimes(3);
      expect(run.mock.calls[2]?.[0].resolveColumn('reference')).toBe('completion');
    });

    it('does not restart when a render brings the same pairs in a fresh object', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const make = () => [check('input-col', run, { column: 'input' })];
      const { result, rerender } = setup({
        ...base,
        checks: make(),
        rows,
        mapping: { input: 'prompt' },
      });
      await waitFor(() => expect(result.current.isValid).toBe(true));

      rerender({ ...base, checks: make(), rows, mapping: { input: 'prompt' } });
      await new Promise((resolve) => setTimeout(resolve, 0));

      expect(run).toHaveBeenCalledTimes(1);
      expect(result.current.status).toBe('settled');
      expect(result.current.isValid).toBe(true);
    });

    it('reruns once for a new rows array even with the same contents', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const checks = [check('input-col', run, { column: 'input' })];
      const mapping = { input: 'prompt' };
      const { result, rerender } = setup({ ...base, checks, rows, mapping });
      await waitFor(() => expect(result.current.isValid).toBe(true));
      expect(run).toHaveBeenCalledTimes(1);

      const fresh = [{ prompt: 'a' }];
      rerender({ ...base, checks, rows: fresh, mapping });

      await waitFor(() => expect(run).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(result.current.isValid).toBe(true));
      expect(run).toHaveBeenCalledTimes(2);
      expect(run.mock.calls[1]?.[0].rows).toBe(fresh);
    });

    it('leaves a column check not checked while no file is chosen', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({
        checks: [check('listing'), check('input-col', run, { column: 'input' })],
        fileset: fileset('one'),
        files: [chosen],
        rows,
        mapping: { input: 'prompt' },
      });

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(run).not.toHaveBeenCalled();
      expect(states(result)).toEqual({ listing: 'passed', 'input-col': 'not-checked' });
      expect(result.current.isValid).toBe(false);
    });

    it('stays idle with every check not checked while the rows are not loaded', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({
        ...base,
        checks: [check('listing', run), check('input-col', run, { column: 'input' })],
        mapping: { input: 'prompt' },
      });
      await new Promise((resolve) => setTimeout(resolve, 0));

      expect(run).not.toHaveBeenCalled();
      expect(result.current.status).toBe('idle');
      expect(states(result)).toEqual({ listing: 'not-checked', 'input-col': 'not-checked' });
      expect(result.current.isValid).toBe(false);
    });

    it('does not wait for rows when no check needs a column', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const { result } = setup({ ...base, checks: [check('a', run)] });

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(run).toHaveBeenCalledTimes(1);
      expect(states(result)).toEqual({ a: 'passed' });
      expect(result.current.isValid).toBe(true);
    });

    it('keeps a dependent of a check that needs mapping not checked', async () => {
      const dependent = vi.fn(() => true);
      const { result } = setup({
        ...base,
        checks: [
          check('input-col', () => true, { column: 'input' }),
          check('after', dependent, { dependsOn: ['input-col'] }),
        ],
        rows,
      });

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(dependent).not.toHaveBeenCalled();
      expect(states(result)).toEqual({ 'input-col': 'needs-mapping', after: 'not-checked' });
      expect(result.current.isValid).toBe(false);
    });

    it('is invalid for rows whose results belong to earlier rows', async () => {
      const checks = [check('input-col', () => true, { column: 'input' })];
      const mapping = { input: 'prompt' };
      const { result, rerender } = setup({ ...base, checks, rows, mapping });
      await waitFor(() => expect(result.current.isValid).toBe(true));

      rerender({ ...base, checks, rows: [{ prompt: 'b' }], mapping });

      expect(result.current.isValid).toBe(false);
      expect(result.current.status).toBe('checking');

      await waitFor(() => expect(result.current.status).toBe('settled'));
      expect(result.current.isValid).toBe(true);
    });

    it('restarts when a check is pointed at another required column under the same id', async () => {
      const run = vi.fn<FilesetValidationCheck['run']>(() => true);
      const mapping = { input: 'prompt' };
      const { result, rerender } = setup({
        ...base,
        checks: [check('col', run, { column: 'input' })],
        rows,
        mapping,
      });
      await waitFor(() => expect(states(result)).toEqual({ col: 'passed' }));
      expect(run).toHaveBeenCalledTimes(1);

      rerender({ ...base, checks: [check('col', run, { column: 'reference' })], rows, mapping });

      await waitFor(() => expect(states(result)).toEqual({ col: 'needs-mapping' }));
      expect(result.current.isValid).toBe(false);
      expect(run).toHaveBeenCalledTimes(1);
    });
  });
});
