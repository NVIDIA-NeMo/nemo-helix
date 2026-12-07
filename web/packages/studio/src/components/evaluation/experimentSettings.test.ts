// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  EXPERIMENT_SETTINGS_DEFAULTS,
  experimentSettingsFrom,
  experimentSettingsPayload,
} from '@studio/components/evaluation/experimentSettings';

describe('experiment settings: type', () => {
  it('defaults to not specified', () => {
    expect(EXPERIMENT_SETTINGS_DEFAULTS.type).toBe('');
  });

  it.each(['model', 'agent'] as const)('sends a %s type as it is', (type) => {
    expect(experimentSettingsPayload({ ...EXPERIMENT_SETTINGS_DEFAULTS, type }).type).toBe(type);
  });

  it('sends an unspecified type as an explicit null, not an omission', () => {
    // An omitted type means "keep what is stored" on update, so only null can clear it.
    const payload = experimentSettingsPayload(EXPERIMENT_SETTINGS_DEFAULTS);
    expect(payload).toHaveProperty('type', null);
  });

  it.each([
    ['model', 'model'],
    ['agent', 'agent'],
    [null, ''],
    [undefined, ''],
  ] as const)('reads %s off an experiment as %j', (stored, expected) => {
    expect(experimentSettingsFrom({ type: stored }).type).toBe(expected);
  });

  it('round-trips an experiment through the form and back', () => {
    const settings = experimentSettingsFrom({ type: 'agent', description: 'd' });
    expect(experimentSettingsPayload(settings)).toMatchObject({ type: 'agent', description: 'd' });
  });
});
