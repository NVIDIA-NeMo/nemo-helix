// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CustomizationBackend, getCustomizationBackend } from '@studio/util/customizationBackend';

describe('getCustomizationBackend', () => {
  it('detects each backend from its spec shape', () => {
    expect(getCustomizationBackend({ parallelism: {} })).toBe(CustomizationBackend.automodel);
    expect(getCustomizationBackend({ hardware: {} })).toBe(CustomizationBackend.unsloth);
    expect(getCustomizationBackend({ training: { type: 'grpo' } })).toBe(CustomizationBackend.rl);
  });

  it('rejects null, arrays and unknown RL training types', () => {
    expect(getCustomizationBackend(null)).toBeUndefined();
    expect(getCustomizationBackend([])).toBeUndefined();
    expect(getCustomizationBackend({ training: [] })).toBeUndefined();
    expect(getCustomizationBackend({ training: { type: 'sft' } })).toBeUndefined();
  });
});
