// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  GO_TO_SHORTCUTS,
  resolveGoToTargets,
} from '@studio/components/KeyboardShortcuts/shortcuts';

describe('GO_TO_SHORTCUTS', () => {
  it('uses each second key once', () => {
    const keys = GO_TO_SHORTCUTS.map(({ key }) => key);
    expect(new Set(keys).size).toBe(keys.length);
  });
});

describe('resolveGoToTargets', () => {
  it('maps only the shortcuts whose page the nav shows', () => {
    const targets = resolveGoToTargets([
      {
        group: 'Workspace',
        items: [
          { id: 'jobs', slotLabel: 'Jobs', href: '/w/jobs' },
          { id: 'settings', slotLabel: 'Settings', href: '/w/settings' },
        ],
      },
    ]);

    expect(targets).toEqual(
      new Map([
        ['j', '/w/jobs'],
        ['s', '/w/settings'],
      ])
    );
  });
});
