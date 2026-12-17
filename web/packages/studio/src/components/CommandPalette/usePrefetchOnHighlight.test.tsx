// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import { usePrefetchOnHighlight } from '@studio/components/CommandPalette/usePrefetchOnHighlight';
import { renderHook, waitFor } from '@testing-library/react';

vi.mock('@nemo/common/src/utils/prefetchRoute', () => ({ prefetchRoute: vi.fn() }));

const PATHS = new Map([
  ['nav.agents', '/workspaces/w/agents?tab=mine'],
  ['action.theme', ''],
]);

const addRow = (commandId: string) => {
  const row = document.createElement('div');
  row.dataset.commandId = commandId;
  document.body.append(row);
  return row;
};

describe('usePrefetchOnHighlight', () => {
  // The shared test setup stubs MutationObserver out for KUI; this hook needs the real one.
  beforeAll(() => vi.unstubAllGlobals());

  afterEach(() => {
    document.body.replaceChildren();
    vi.mocked(prefetchRoute).mockClear();
  });

  it("prefetches the highlighted row's page, without its query", async () => {
    const row = addRow('nav.agents');
    renderHook(() => usePrefetchOnHighlight(true, PATHS));

    row.setAttribute('data-active-item', 'true');

    await waitFor(() => expect(prefetchRoute).toHaveBeenCalledWith('/workspaces/w/agents'));
  });

  it('ignores rows without a path and rows losing the highlight', async () => {
    const actionRow = addRow('action.theme');
    const pageRow = addRow('nav.agents');
    pageRow.setAttribute('data-active-item', 'true');
    renderHook(() => usePrefetchOnHighlight(true, PATHS));
    vi.mocked(prefetchRoute).mockClear();

    actionRow.setAttribute('data-active-item', 'true');
    pageRow.removeAttribute('data-active-item');
    // Flush the observer: a highlight that does prefetch, queued after the two that don't.
    addRow('nav.agents').setAttribute('data-active-item', 'true');

    await waitFor(() => expect(prefetchRoute).toHaveBeenCalledTimes(1));
  });

  it('prefetches the row already highlighted when the palette opens', () => {
    addRow('nav.agents').setAttribute('data-active-item', 'true');

    renderHook(() => usePrefetchOnHighlight(true, PATHS));

    expect(prefetchRoute).toHaveBeenCalledWith('/workspaces/w/agents');
  });

  it('prefetches a row that is drawn already highlighted', async () => {
    renderHook(() => usePrefetchOnHighlight(true, PATHS));

    const list = document.createElement('div');
    const row = document.createElement('div');
    row.dataset.commandId = 'nav.agents';
    row.setAttribute('data-active-item', 'true');
    list.append(row);
    document.body.append(list);

    await waitFor(() => expect(prefetchRoute).toHaveBeenCalledWith('/workspaces/w/agents'));
  });

  it('does nothing while the palette is closed', async () => {
    const row = addRow('nav.agents');
    renderHook(() => usePrefetchOnHighlight(false, PATHS));

    row.setAttribute('data-active-item', 'true');
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(prefetchRoute).not.toHaveBeenCalled();
  });
});
