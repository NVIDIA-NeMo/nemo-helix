// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useRegisterCommands } from '@studio/components/CommandPalette/hooks';
import { usePageCommands, type PageAction } from '@studio/components/CommandPalette/pageCommands';
import { renderHook } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/hooks', () => ({ useRegisterCommands: vi.fn() }));

const registered = () => vi.mocked(useRegisterCommands).mock.lastCall?.[0] ?? [];

const renderActions = (initial: PageAction[]) =>
  renderHook((actions: PageAction[]) => usePageCommands(actions), { initialProps: initial });

describe('usePageCommands', () => {
  it('re-registers when only the keywords change, e.g. moving to another agent', () => {
    const action = { id: 'agent.optimize', title: 'Optimize agent', perform: vi.fn() };
    const { rerender } = renderActions([{ ...action, keywords: ['agent-a'] }]);

    rerender([{ ...action, keywords: ['agent-b'] }]);

    expect(registered()[0].keywords).toEqual(['agent-b']);
  });

  it("doesn't run an action the page has disabled since the palette listed it", () => {
    const perform = vi.fn();
    const { rerender } = renderActions([{ id: 'job.cancel', title: 'Cancel job', perform }]);
    const listed = registered()[0];

    rerender([{ id: 'job.cancel', title: 'Cancel job', enabled: false, perform }]);
    listed.perform();

    expect(perform).not.toHaveBeenCalled();
  });

  it('runs the latest handler for an enabled action', () => {
    const first = vi.fn();
    const latest = vi.fn();
    const { rerender } = renderActions([{ id: 'job.cancel', title: 'Cancel job', perform: first }]);
    const listed = registered()[0];

    rerender([{ id: 'job.cancel', title: 'Cancel job', perform: latest }]);
    listed.perform();

    expect(first).not.toHaveBeenCalled();
    expect(latest).toHaveBeenCalledOnce();
  });
});
