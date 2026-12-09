// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MAX_RECENTS, pushRecent } from '@studio/components/CommandPalette/recents';

const agentPath = '/workspaces/default/agents/calc';

describe('pushRecent', () => {
  it('moves a repeated id to the top', () => {
    const recents = [
      { id: 'nav.agents', title: 'Agents' },
      { id: 'nav.playground', title: 'Playground' },
    ];
    expect(pushRecent(recents, { id: 'nav.playground', title: 'Playground' })).toEqual([
      { id: 'nav.playground', title: 'Playground' },
      { id: 'nav.agents', title: 'Agents' },
    ]);
  });

  it('keeps one row when a search result and its page visit share a path', () => {
    const picked = [{ id: 'resource.agent.calc', title: 'calc', path: agentPath }];
    const visit = { id: `page:${agentPath}`, title: 'calc', path: agentPath };
    expect(pushRecent(picked, visit)).toEqual([visit]);
  });

  it('keeps entries without a path apart', () => {
    const recents = [{ id: 'theme.toggle', title: 'Toggle theme' }];
    expect(pushRecent(recents, { id: 'sidebar.toggle', title: 'Collapse sidebar' })).toHaveLength(
      2
    );
  });

  it(`caps the list at ${MAX_RECENTS}`, () => {
    const recents = Array.from({ length: MAX_RECENTS }, (_, i) => ({
      id: `c${i}`,
      title: `C${i}`,
    }));
    const next = pushRecent(recents, { id: 'new', title: 'New' });
    expect(next).toHaveLength(MAX_RECENTS);
    expect(next[0].id).toBe('new');
  });
});
