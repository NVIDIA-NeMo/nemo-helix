// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  budgetBelowMaxTokens,
  capReasoningBudget,
  clampBudget,
  reasoningOptions,
  sharedReasoningControls,
} from '@nemo/common/src/components/ReasoningSelect/utils';

const labels = (controls: Parameters<typeof reasoningOptions>[0]) =>
  reasoningOptions(controls).map((option) => option.label);

describe('reasoningOptions', () => {
  it('offers the effort levels and flags once each, with none folded into Off', () => {
    expect(
      labels({
        effort_levels: ['none', 'low', 'high'],
        effort_flags: { low: 'low_effort', max: null },
      })
    ).toEqual(['Model default', 'Off', 'low', 'high', 'max']);
  });

  it('offers On and Off for a model with only a toggle', () => {
    expect(labels({ thinking_toggle: 'enable_thinking' })).toEqual(['Model default', 'Off', 'On']);
  });

  it('does not offer Off for a model that always reasons', () => {
    expect(labels({ always_on: true, effort_levels: ['low', 'high'] })).toEqual([
      'Model default',
      'low',
      'high',
    ]);
  });

  it('does not offer Off for effort levels that have no off level or switch', () => {
    expect(labels({ effort_levels: ['low', 'high'] })).toEqual(['Model default', 'low', 'high']);
  });

  it('offers Off when the provider checks effort itself and lists no levels', () => {
    expect(labels({ upstream_validates: true })).toEqual(['Model default', 'Off']);
  });

  it('maps each option to the gateway reasoning setting', () => {
    expect(
      reasoningOptions({ effort_levels: ['none', 'low'] }).map((option) => option.setting)
    ).toEqual([undefined, { enabled: false }, { effort: 'low' }]);
  });
});

describe('clampBudget', () => {
  it('raises a value to the minimum when the budget has no maximum', () => {
    expect(clampBudget(20, { field: 'thinking_budget', minimum: 1024 })).toBe(1024);
  });

  it('keeps a value within the bounds', () => {
    expect(clampBudget(2048, { field: 'thinking_budget', minimum: 1024, maximum: 4096 })).toBe(
      2048
    );
    expect(clampBudget(9000, { field: 'thinking_budget', minimum: 1024, maximum: 4096 })).toBe(
      4096
    );
  });
});

describe('budgetBelowMaxTokens', () => {
  it('lowers the budget maximum below max_tokens', () => {
    expect(
      budgetBelowMaxTokens({ budget: { field: 'b', minimum: 1, maximum: 8192 } }, 512)?.budget
    ).toEqual({ field: 'b', minimum: 1, maximum: 511 });
  });

  it('keeps a budget maximum already below max_tokens', () => {
    expect(budgetBelowMaxTokens({ budget: { field: 'b', maximum: 256 } }, 512)?.budget).toEqual({
      field: 'b',
      maximum: 256,
    });
  });

  it('leaves controls without a budget unchanged', () => {
    const controls = { effort_levels: ['low'] };
    expect(budgetBelowMaxTokens(controls, 512)).toBe(controls);
  });

  it("drops the budget when max_tokens leaves no room above the model's minimum", () => {
    expect(
      budgetBelowMaxTokens(
        { effort_levels: ['low'], budget: { field: 'thinking_budget', minimum: 1024 } },
        512
      )
    ).toEqual({ effort_levels: ['low'] });
  });
});

describe('capReasoningBudget', () => {
  it('lowers a budget at or above max_tokens', () => {
    expect(capReasoningBudget({ effort: 'low', max_tokens: 512 }, 512)).toEqual({
      effort: 'low',
      max_tokens: 511,
    });
  });

  it('keeps a budget below max_tokens', () => {
    const setting = { max_tokens: 100 };
    expect(capReasoningBudget(setting, 512)).toBe(setting);
  });

  it("drops the budget rather than lower it under the model's minimum", () => {
    expect(capReasoningBudget({ enabled: true, max_tokens: 2048 }, 512, 1024)).toEqual({
      enabled: true,
    });
  });
});

describe('sharedReasoningControls', () => {
  it("returns one model's controls unchanged", () => {
    const controls = { effort_levels: ['low'] };
    expect(sharedReasoningControls([controls])).toBe(controls);
  });

  it("is unknown when any model's controls are unknown", () => {
    expect(sharedReasoningControls([{ effort_levels: ['low'] }, undefined])).toBeUndefined();
  });

  it('offers only the choices every model accepts', () => {
    const shared = sharedReasoningControls([
      { effort_levels: ['none', 'low', 'high'], thinking_toggle: 'enable_thinking' },
      { effort_levels: ['low', 'medium'] },
    ]);
    expect(labels(shared!)).toEqual(['Model default', 'low']);
  });

  it('keeps On and Off when every model can switch reasoning', () => {
    const shared = sharedReasoningControls([
      { thinking_toggle: 'enable_thinking' },
      { system_prompt_switch: { on: '/think', off: '/no_think' } },
    ]);
    expect(labels(shared!)).toEqual(['Model default', 'Off', 'On']);
  });

  it('narrows the budget to the range every model accepts', () => {
    expect(
      sharedReasoningControls([
        { budget: { field: 'reasoning_budget', minimum: 1, maximum: 32768 } },
        { budget: { field: 'thinking_budget', minimum: 1024, maximum: 8192 } },
      ])?.budget
    ).toEqual({ field: 'reasoning_budget', minimum: 1024, maximum: 8192 });
  });

  it('offers an effort one model lists as a level and another as a flag', () => {
    const shared = sharedReasoningControls([
      { effort_levels: ['low', 'medium', 'high'] },
      { effort_flags: { low: 'low_effort', high: null } },
    ]);
    expect(labels(shared!)).toEqual(['Model default', 'low', 'high']);
  });

  it('offers no Off when any model always reasons', () => {
    const shared = sharedReasoningControls([
      { always_on: true, upstream_validates: true },
      { upstream_validates: true },
    ]);
    expect(labels(shared!)).toEqual(['Model default']);
  });

  it('drops the budget when the models share no budget range', () => {
    expect(
      sharedReasoningControls([
        { budget: { field: 'b', maximum: 512 } },
        { budget: { field: 'b', minimum: 1024 } },
      ])?.budget
    ).toBeUndefined();
  });

  it('drops the budget unless every model has one', () => {
    expect(
      sharedReasoningControls([{ budget: { field: 'b', maximum: 8192 } }, { effort_levels: [] }])
        ?.budget
    ).toBeUndefined();
  });
});
