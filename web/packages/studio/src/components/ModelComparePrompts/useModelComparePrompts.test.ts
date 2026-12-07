// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelComparePrompts } from '@studio/components/ModelComparePrompts/useModelComparePrompts';
import { act, renderHook, waitFor } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  createCompletion: vi.fn(),
}));

vi.mock('@nemo/common/src/hooks/useChatCompletion', () => ({
  useChatCompletion: () => ({ mutateAsync: mocks.createCompletion }),
}));

interface PendingCompletion {
  signal: AbortSignal;
  resolve: (content: string) => void;
}

const MODELS = [{ id: 1, modelURN: 'ws/model' }];

const completionFor = (content: string) => ({
  choices: [{ message: { content } }],
  usage: { completion_tokens: 1 },
});

const holdCompletions = (): PendingCompletion[] => {
  const pending: PendingCompletion[] = [];
  mocks.createCompletion.mockImplementation(
    ({ signal }: { signal: AbortSignal }) =>
      new Promise((resolve) => {
        pending.push({ signal, resolve: (content) => resolve(completionFor(content)) });
      })
  );
  return pending;
};

const renderWithPrompts = async () => {
  const view = renderHook(() => useModelComparePrompts({ workspace: 'ws', models: MODELS }));
  act(() => {
    view.result.current.handleDatasetSelect('calculator-agent');
  });
  await waitFor(() => expect(view.result.current.promptRows.length).toBeGreaterThan(1));
  return view;
};

const responsesOf = (rows: ReturnType<typeof useModelComparePrompts>['promptRows']) =>
  rows.map((row) => row.responses[1]?.text);

describe('useModelComparePrompts', () => {
  beforeEach(() => {
    mocks.createCompletion.mockReset();
  });

  it('aborts the in-flight run on unmount', async () => {
    const pending = holdCompletions();
    const { result, unmount } = await renderWithPrompts();

    act(() => {
      void result.current.runInference();
    });
    await waitFor(() => expect(pending.length).toBeGreaterThan(0));
    expect(pending[0]?.signal.aborted).toBe(false);

    unmount();

    expect(pending.every(({ signal }) => signal.aborted)).toBe(true);
  });

  it('keeps finished cells and drops late results after a cancel', async () => {
    const pending = holdCompletions();
    const { result } = await renderWithPrompts();

    act(() => {
      void result.current.runInference();
    });
    await waitFor(() => expect(pending.length).toBeGreaterThan(1));

    await act(async () => {
      pending[0]?.resolve('first');
    });
    act(() => {
      result.current.cancelRun();
    });
    await act(async () => {
      pending[1]?.resolve('late');
    });

    const responses = responsesOf(result.current.promptRows);
    expect(responses[0]).toBe('first');
    expect(responses).not.toContain('late');
    expect(result.current.isRunning).toBe(false);
  });
});
