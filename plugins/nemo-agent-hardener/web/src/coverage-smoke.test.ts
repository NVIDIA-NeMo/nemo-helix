// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';

describe('agent-hardener web module graph', () => {
  it('imports every non-test module', () => {
    const modules = import.meta.glob(['./**/*.{ts,tsx}', '!./**/*.test.{ts,tsx}'], {
      eager: true,
      import: '*',
    });
    expect(Object.keys(modules).length).toBeGreaterThan(50);
  });
});
