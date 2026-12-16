// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isPluginModule } from '@studio/plugins/utils';

describe('isPluginModule', () => {
  const base = { Root: () => null, navItems: () => [] };

  it('accepts a module without the optional commands export', () => {
    expect(isPluginModule(base)).toBe(true);
  });

  it('accepts a commands function', () => {
    expect(isPluginModule({ ...base, commands: () => [] })).toBe(true);
  });

  it('rejects a commands export that is not a function', () => {
    expect(isPluginModule({ ...base, commands: [] })).toBe(false);
  });
});
