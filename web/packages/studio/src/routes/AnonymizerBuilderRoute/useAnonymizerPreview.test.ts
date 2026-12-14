// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { PreviewRequest } from '@nemo/sdk/generated/anonymizer/schema';
import { streamAnonymizerPreview } from '@studio/routes/AnonymizerBuilderRoute/previewApi';
import { useAnonymizerPreview } from '@studio/routes/AnonymizerBuilderRoute/useAnonymizerPreview';
import { act, renderHook, waitFor } from '@testing-library/react';

vi.mock('@studio/routes/AnonymizerBuilderRoute/previewApi', () => ({
  streamAnonymizerPreview: vi.fn(),
}));

const streamMock = vi.mocked(streamAnonymizerPreview);

const requestFor = (name: string): PreviewRequest => ({ name }) as unknown as PreviewRequest;

const deferred = <T>(): { promise: Promise<T>; resolve: (value: T) => void } => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
};

const renderPreview = (getRequest: () => Promise<PreviewRequest | undefined>) =>
  renderHook(() => useAnonymizerPreview({ workspace: 'default', accessToken: 't', getRequest }));

beforeEach(() => {
  streamMock.mockReset();
});

describe('useAnonymizerPreview', () => {
  it('ignores a run whose request resolves after a newer one started', async () => {
    const first = deferred<PreviewRequest | undefined>();
    const second = deferred<PreviewRequest | undefined>();
    const pending = [first.promise, second.promise];
    const getRequest = vi.fn(() => pending.shift() ?? Promise.resolve(undefined));

    streamMock.mockImplementation(async (_workspace, request, _token, _signal, onFrame) => {
      onFrame({
        kind: 'trace_dataset',
        records: [{ from: (request as unknown as { name: string }).name }],
        original_text_column: 'text',
      });
    });

    const { result } = renderPreview(getRequest);

    act(() => {
      void result.current.runPreview();
      void result.current.runPreview();
    });

    await act(async () => {
      second.resolve(requestFor('second'));
      first.resolve(requestFor('first'));
      await Promise.resolve();
    });

    await waitFor(() => expect(streamMock).toHaveBeenCalledTimes(1));
    expect(result.current.result.records).toEqual([{ from: 'second' }]);
  });

  it('surfaces an error when building the request throws', async () => {
    const getRequest = vi.fn(() => Promise.reject(new Error('Could not validate the form.')));

    const { result } = renderPreview(getRequest);

    await act(async () => {
      await result.current.runPreview();
    });

    expect(result.current.error).toBe('Could not validate the form.');
    expect(streamMock).not.toHaveBeenCalled();
  });

  it('stays idle when the form has no request to preview', async () => {
    const getRequest = vi.fn(() => Promise.resolve(undefined));

    const { result } = renderPreview(getRequest);

    await act(async () => {
      await result.current.runPreview();
    });

    expect(result.current.hasRun).toBe(false);
    expect(result.current.isPreviewing).toBe(false);
    expect(streamMock).not.toHaveBeenCalled();
  });

  it('aborts the in-flight run on unmount', async () => {
    streamMock.mockImplementation(() => new Promise(() => {}));
    const { result, unmount } = renderPreview(() => Promise.resolve(requestFor('only')));

    await act(async () => {
      void result.current.runPreview();
    });
    await waitFor(() => expect(streamMock).toHaveBeenCalledTimes(1));
    const signal = streamMock.mock.calls[0]?.[3] as AbortSignal;
    expect(signal.aborted).toBe(false);

    unmount();

    expect(signal.aborted).toBe(true);
  });

  it('tracks the stage and latest progress message while running', async () => {
    let finish!: () => void;
    streamMock.mockImplementation(async (_workspace, _request, _token, _signal, onFrame) => {
      onFrame({ kind: 'log', level: 'info', message: 'detection labels in scope: (default)' });
      onFrame({
        kind: 'progress',
        event: 'stage_changed',
        stage: 'Running entity detection',
        elapsed_seconds: 1,
        model_calls_completed: 0,
        message: 'Running entity detection',
      });
      onFrame({
        kind: 'progress',
        event: 'waiting',
        elapsed_seconds: 30,
        model_calls_completed: 1,
        message: 'Waiting for a response from nvidia/lightning (nvidia-build).',
      });
      await new Promise<void>((resolve) => {
        finish = resolve;
      });
    });
    const { result } = renderPreview(() => Promise.resolve(requestFor('only')));

    await act(async () => {
      void result.current.runPreview();
    });

    await waitFor(() => expect(result.current.stage).toBe('Running entity detection'));
    expect(result.current.progressMessage).toBe(
      'Waiting for a response from nvidia/lightning (nvidia-build).'
    );
    expect(result.current.startedAt).toBeInstanceOf(Date);
    expect(result.current.lastActivityAt).toBeInstanceOf(Date);

    await act(async () => {
      finish();
    });

    await waitFor(() => expect(result.current.isPreviewing).toBe(false));
    expect(result.current.startedAt).toBeUndefined();
    expect(result.current.lastActivityAt).toBeUndefined();
  });

  it('clears the progress message when the stage changes', async () => {
    streamMock.mockImplementation(async (_workspace, _request, _token, _signal, onFrame) => {
      onFrame({
        kind: 'progress',
        event: 'model_call_finished',
        stage: 'Running entity detection',
        elapsed_seconds: 20,
        model_calls_completed: 1,
        message: 'Model call 1 finished (nvidia/lightning (nvidia-build)).',
      });
      onFrame({
        kind: 'progress',
        event: 'stage_changed',
        stage: 'Running rewrite pipeline',
        elapsed_seconds: 21,
        model_calls_completed: 1,
        message: 'Running rewrite pipeline',
      });
      await new Promise<void>(() => undefined);
    });
    const { result } = renderPreview(() => Promise.resolve(requestFor('only')));

    await act(async () => {
      void result.current.runPreview();
    });

    await waitFor(() => expect(result.current.stage).toBe('Running rewrite pipeline'));
    expect(result.current.progressMessage).toBeUndefined();
  });

  it('counts a model download frame as activity', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let sendDownloadFrame!: () => void;
    streamMock.mockImplementation(async (_workspace, _request, _token, _signal, onFrame) => {
      sendDownloadFrame = () =>
        onFrame({
          kind: 'model_download',
          status: 'complete',
          message: 'PII detector model ready.',
        });
      await new Promise<void>(() => undefined);
    });
    const { result } = renderPreview(() => Promise.resolve(requestFor('only')));

    await act(async () => {
      void result.current.runPreview();
    });
    const startedActivity = result.current.lastActivityAt;
    vi.advanceTimersByTime(5000);
    await act(async () => {
      sendDownloadFrame();
    });

    expect(result.current.lastActivityAt?.getTime()).toBeGreaterThan(
      startedActivity?.getTime() ?? 0
    );
    vi.useRealTimers();
  });
});
