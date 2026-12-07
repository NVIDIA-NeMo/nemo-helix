// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRow } from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import {
  useFieldMapping,
  type UseFieldMappingOptions,
} from '@nemo/common/src/components/FilesetPicker/useFieldMapping';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { act, renderHook, waitFor } from '@testing-library/react';

const fileset = (name: string): FilesetOutput =>
  ({ id: `default/${name}`, name, workspace: 'default' }) as FilesetOutput;

const file = (path: string, size = 10): FilesetFileOutput =>
  ({ path, size, file_ref: path, file_url: path }) as FilesetFileOutput;

const PROMPT_ROWS: SampleRow[] = [
  { input: 'a', completion: 'b', prompt: 'c' },
  { input: 'd', completion: 'e', prompt: 'f' },
];

/** A read the test settles by hand. */
interface PendingRead {
  path: string;
  signal: AbortSignal;
  resolve: (rows: readonly SampleRow[]) => void;
  reject: (error: Error) => void;
}

const createReader = () => {
  const reads: PendingRead[] = [];
  const readSampleRows = vi.fn((path: string, signal: AbortSignal) => {
    const { promise, resolve, reject } = Promise.withResolvers<readonly SampleRow[]>();
    reads.push({ path, signal, resolve, reject });
    return promise;
  });
  return { reads, readSampleRows };
};

const REQUIRED = ['input', 'reference'];

const setup = (initial: Partial<UseFieldMappingOptions> = {}) => {
  const reader = createReader();
  const view = renderHook(
    (props: Partial<UseFieldMappingOptions>) =>
      useFieldMapping({
        requiredColumns: REQUIRED,
        readSampleRows: reader.readSampleRows,
        ...props,
      }),
    {
      initialProps: {
        fileset: fileset('one'),
        file: file('a.jsonl'),
        ...initial,
      } as Partial<UseFieldMappingOptions>,
    }
  );
  return { ...view, ...reader };
};

/** Setup with a chosen file whose rows have loaded. */
const setupLoaded = async (initial: Partial<UseFieldMappingOptions> = {}) => {
  const view = setup(initial);
  await act(async () => view.reads[0]?.resolve(PROMPT_ROWS));
  await waitFor(() => expect(view.result.current.rows).toBe(PROMPT_ROWS));
  return view;
};

describe('useFieldMapping', () => {
  describe('inactive', () => {
    it('does nothing without a chosen file', () => {
      const { result, readSampleRows } = setup({ file: undefined });

      expect(result.current).toMatchObject({
        active: false,
        rows: undefined,
        columns: [],
        mapping: {},
        isLoadingRows: false,
      });
      expect(readSampleRows).not.toHaveBeenCalled();
    });

    it('does nothing when the form declares no required columns', () => {
      const { result, readSampleRows } = setup({ requiredColumns: [] });

      expect(result.current).toMatchObject({
        active: false,
        rows: undefined,
        columns: [],
        mapping: {},
        isLoadingRows: false,
      });
      expect(readSampleRows).not.toHaveBeenCalled();
    });
  });

  describe('loading', () => {
    it('reads the chosen file once and reports its columns in first-seen order', async () => {
      const { result, reads, readSampleRows } = setup();

      expect(result.current.active).toBe(true);
      expect(result.current.isLoadingRows).toBe(true);
      expect(result.current.rows).toBeUndefined();
      expect(result.current.columns).toEqual([]);
      expect(result.current.mapping).toEqual({});

      await act(async () => reads[0]?.resolve([{ b: 1 }, { a: 2, b: 3 }]));

      await waitFor(() => expect(result.current.isLoadingRows).toBe(false));
      expect(result.current.rows).toEqual([{ b: 1 }, { a: 2, b: 3 }]);
      expect(result.current.columns).toEqual(['b', 'a']);
      expect(readSampleRows).toHaveBeenCalledTimes(1);
      expect(readSampleRows).toHaveBeenCalledWith('a.jsonl', expect.any(AbortSignal));
    });

    it('treats an empty file as loaded with no columns', async () => {
      const { result, reads } = setup();

      await act(async () => reads[0]?.resolve([]));

      await waitFor(() => expect(result.current.isLoadingRows).toBe(false));
      expect(result.current.rows).toEqual([]);
      expect(result.current.columns).toEqual([]);
      expect(result.current.mapping).toEqual({});
    });

    it('treats a failed read as loaded with no columns', async () => {
      const { result, reads } = setup();

      await act(async () => reads[0]?.reject(new Error('boom')));

      await waitFor(() => expect(result.current.isLoadingRows).toBe(false));
      expect(result.current.rows).toEqual([]);
      expect(result.current.columns).toEqual([]);
      expect(result.current.mapping).toEqual({});
    });
  });

  describe('mapping', () => {
    it('auto-selects required columns that exist by the same name', async () => {
      const { result } = await setupLoaded();

      expect(result.current.mapping).toEqual({ input: 'input' });
    });

    it('applies explicit choices on top, and explicit wins over auto-select', async () => {
      const { result } = await setupLoaded();

      act(() => result.current.setColumn('reference', 'completion'));
      expect(result.current.mapping).toEqual({ input: 'input', reference: 'completion' });

      act(() => result.current.setColumn('input', 'prompt'));
      expect(result.current.mapping).toEqual({ input: 'prompt', reference: 'completion' });
    });
  });

  describe('selection change resets at once', () => {
    const changes: [string, Partial<UseFieldMappingOptions>][] = [
      ['file path', { file: file('b.jsonl') }],
      ['file size', { file: file('a.jsonl', 99) }],
      ['fileset', { fileset: fileset('two') }],
      ['required columns', { requiredColumns: ['input', 'reference', 'extra'] }],
    ];

    it.each(changes)(
      'drops rows, columns and choices when the %s changes',
      async (_name, change) => {
        const { result, rerender, reads, readSampleRows } = await setupLoaded();
        act(() => result.current.setColumn('reference', 'completion'));
        expect(result.current.mapping).toEqual({ input: 'input', reference: 'completion' });

        rerender({ fileset: fileset('one'), file: file('a.jsonl'), ...change });

        // Before the new read resolves: nothing from the old selection survives.
        expect(result.current.rows).toBeUndefined();
        expect(result.current.columns).toEqual([]);
        expect(result.current.mapping).toEqual({});
        expect(result.current.isLoadingRows).toBe(true);
        expect(readSampleRows).toHaveBeenCalledTimes(2);

        const newRows = [{ reference: 'x', other: 'y' }];
        await act(async () => reads[1]?.resolve(newRows));

        await waitFor(() => expect(result.current.rows).toBe(newRows));
        expect(result.current.columns).toEqual(['reference', 'other']);
        expect(result.current.mapping).toEqual({ reference: 'reference' });
        expect(result.current.isLoadingRows).toBe(false);
      }
    );

    it('reads the new path', async () => {
      const { rerender, readSampleRows } = await setupLoaded();

      rerender({ fileset: fileset('one'), file: file('b.jsonl') });

      expect(readSampleRows).toHaveBeenLastCalledWith('b.jsonl', expect.any(AbortSignal));
    });

    it('is a no-op for a new requiredColumns array with equal contents', async () => {
      const { result, rerender, readSampleRows } = await setupLoaded();
      act(() => result.current.setColumn('reference', 'completion'));
      const { rows } = result.current;

      rerender({
        fileset: fileset('one'),
        file: file('a.jsonl'),
        requiredColumns: ['input', 'reference'],
      });

      expect(readSampleRows).toHaveBeenCalledTimes(1);
      expect(result.current.rows).toBe(rows);
      expect(result.current.isLoadingRows).toBe(false);
      expect(result.current.mapping).toEqual({ input: 'input', reference: 'completion' });
    });

    it('is a no-op for a new file object with the same path and size', async () => {
      const { result, rerender, readSampleRows } = await setupLoaded();
      act(() => result.current.setColumn('reference', 'completion'));
      const { rows } = result.current;

      rerender({
        fileset: fileset('one'),
        file: file('a.jsonl'),
        readSampleRows: (path, signal) => readSampleRows(path, signal),
      });

      expect(readSampleRows).toHaveBeenCalledTimes(1);
      expect(result.current.rows).toBe(rows);
      expect(result.current.mapping).toEqual({ input: 'input', reference: 'completion' });
    });
  });

  describe('uploading', () => {
    it('resets only when the upload ends', async () => {
      const { result, rerender, reads, readSampleRows } = await setupLoaded();
      act(() => result.current.setColumn('reference', 'completion'));
      const chosen = fileset('one');
      const same = file('a.jsonl');

      rerender({ fileset: chosen, file: same, uploading: true });
      expect(result.current.mapping).toEqual({ input: 'input', reference: 'completion' });
      expect(result.current.rows).toBe(PROMPT_ROWS);
      expect(readSampleRows).toHaveBeenCalledTimes(1);

      rerender({ fileset: chosen, file: same, uploading: false });
      expect(result.current.rows).toBeUndefined();
      expect(result.current.mapping).toEqual({});
      expect(result.current.isLoadingRows).toBe(true);
      expect(readSampleRows).toHaveBeenCalledTimes(2);

      await act(async () => reads[1]?.resolve(PROMPT_ROWS));
      await waitFor(() => expect(result.current.rows).toBe(PROMPT_ROWS));
      expect(result.current.mapping).toEqual({ input: 'input' });
    });
  });

  describe('deselecting', () => {
    it('clears everything at once, and re-selecting the same file starts fresh', async () => {
      const { result, rerender, reads, readSampleRows } = await setupLoaded();
      act(() => result.current.setColumn('reference', 'completion'));

      rerender({ fileset: fileset('one'), file: undefined });
      expect(result.current).toMatchObject({
        active: false,
        rows: undefined,
        columns: [],
        mapping: {},
        isLoadingRows: false,
      });

      rerender({ fileset: fileset('one'), file: file('a.jsonl') });
      expect(result.current.mapping).toEqual({});
      expect(result.current.isLoadingRows).toBe(true);
      expect(readSampleRows).toHaveBeenCalledTimes(2);

      await act(async () => reads[1]?.resolve(PROMPT_ROWS));
      await waitFor(() => expect(result.current.isLoadingRows).toBe(false));
      expect(result.current.mapping).toEqual({ input: 'input' });
    });
  });

  describe('stale reads', () => {
    it('never overwrites the current selection and aborts the superseded read', async () => {
      const { result, rerender, reads } = setup();
      const secondRows = [{ reference: 'r' }];

      rerender({ fileset: fileset('one'), file: file('b.jsonl') });
      expect(reads[0]?.signal.aborted).toBe(true);
      expect(reads[1]?.signal.aborted).toBe(false);

      await act(async () => reads[1]?.resolve(secondRows));
      await waitFor(() => expect(result.current.rows).toBe(secondRows));

      await act(async () => reads[0]?.resolve(PROMPT_ROWS));

      expect(result.current.rows).toBe(secondRows);
      expect(result.current.columns).toEqual(['reference']);
      expect(result.current.isLoadingRows).toBe(false);
    });
  });
});
