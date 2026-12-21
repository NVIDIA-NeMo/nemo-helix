// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  budgetBelowMaxTokens,
  capReasoningBudget,
  clampBudget,
  offeredReasoning,
  reasoningChoices,
  reasoningOptions,
} from '@nemo/common/src/components/ReasoningSelect/utils';
import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';

const choicesFor = (...controlsPerModel: ModelReasoning[]) => reasoningChoices(controlsPerModel)!;

const labels = (...controlsPerModel: ModelReasoning[]) =>
  reasoningOptions(choicesFor(...controlsPerModel)).map((option) => option.label);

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

  it('offers Off and On when the provider checks effort itself and lists no levels', () => {
    expect(labels({ upstream_validates: true })).toEqual(['Model default', 'Off', 'On']);
  });

  it('maps each option to the gateway reasoning setting', () => {
    expect(
      reasoningOptions(choicesFor({ effort_levels: ['none', 'low'] })).map(
        (option) => option.setting
      )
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
  const choices = { efforts: ['low'], canTurnOff: false, canTurnOn: true };

  it('lowers the budget maximum below max_tokens', () => {
    expect(
      budgetBelowMaxTokens({ ...choices, budget: { field: 'b', minimum: 1, maximum: 8192 } }, 512)
        ?.budget
    ).toEqual({ field: 'b', minimum: 1, maximum: 511 });
  });

  it('keeps a budget maximum already below max_tokens', () => {
    expect(
      budgetBelowMaxTokens({ ...choices, budget: { field: 'b', maximum: 256 } }, 512)?.budget
    ).toEqual({ field: 'b', maximum: 256 });
  });

  it('leaves choices without a budget unchanged', () => {
    expect(budgetBelowMaxTokens(choices, 512)).toBe(choices);
  });

  it("drops the budget when max_tokens leaves no room above the model's minimum", () => {
    expect(
      budgetBelowMaxTokens({ ...choices, budget: { field: 'thinking_budget', minimum: 1024 } }, 512)
    ).toEqual(choices);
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

  it("raises a budget typed under the model's minimum", () => {
    expect(capReasoningBudget({ enabled: true, max_tokens: 512 }, 2048, 1024)).toEqual({
      enabled: true,
      max_tokens: 1024,
    });
  });
});

describe('offeredReasoning', () => {
  it('keeps a setting the choices offer', () => {
    const setting = { effort: 'high' };
    expect(offeredReasoning(setting, choicesFor({ effort_levels: ['low', 'high'] }))).toBe(setting);
  });

  it('drops an effort the choices no longer offer', () => {
    expect(
      offeredReasoning({ effort: 'high' }, choicesFor({ effort_levels: ['low'] }))
    ).toBeUndefined();
  });

  it('drops the setting when the choices are unknown', () => {
    expect(offeredReasoning({ effort: 'high' }, undefined)).toBeUndefined();
  });

  it('keeps the budget within the range the choices allow', () => {
    expect(
      offeredReasoning(
        { enabled: true, max_tokens: 8 },
        choicesFor({ thinking_toggle: 't', budget: { field: 'b', minimum: 128, maximum: 511 } })
      )
    ).toEqual({ enabled: true, max_tokens: 128 });
  });

  it('drops the budget when the choices offer none', () => {
    expect(
      offeredReasoning({ enabled: true, max_tokens: 100 }, choicesFor({ thinking_toggle: 't' }))
    ).toEqual({ enabled: true });
  });
});

describe('reasoningChoices', () => {
  it("is unknown when any model's controls are unknown", () => {
    expect(reasoningChoices([{ effort_levels: ['low'] }, undefined])).toBeUndefined();
  });

  it('offers only the efforts every model accepts', () => {
    expect(
      labels(
        { effort_levels: ['none', 'low', 'high'], thinking_toggle: 'enable_thinking' },
        { effort_levels: ['low', 'medium'] }
      )
    ).toEqual(['Model default', 'low']);
  });

  it('keeps On and Off when every model can switch reasoning', () => {
    expect(
      labels(
        { thinking_toggle: 'enable_thinking' },
        { system_prompt_switch: { on: '/think', off: '/no_think' } }
      )
    ).toEqual(['Model default', 'Off', 'On']);
  });

  it('narrows the budget to the range every model accepts', () => {
    expect(
      reasoningChoices([
        { budget: { field: 'reasoning_budget', minimum: 1, maximum: 32768 } },
        { budget: { field: 'thinking_budget', minimum: 1024, maximum: 8192 } },
      ])?.budget
    ).toEqual({ field: 'reasoning_budget', minimum: 1024, maximum: 8192 });
  });

  it('offers an effort one model lists as a level and another as a flag', () => {
    expect(
      labels(
        { effort_levels: ['low', 'medium', 'high'] },
        { effort_flags: { low: 'l', high: null } }
      )
    ).toEqual(['Model default', 'low', 'high']);
  });

  it('offers Off when every model can turn reasoning off its own way', () => {
    expect(
      labels({ effort_levels: ['none', 'low'] }, { thinking_toggle: 'enable_thinking' })
    ).toEqual(['Model default', 'Off', 'On']);
  });

  it("offers another model's efforts when one passes any effort to its provider", () => {
    expect(labels({ upstream_validates: true }, { effort_levels: ['low', 'high'] })).toEqual([
      'Model default',
      'low',
      'high',
    ]);
    expect(labels({ effort_levels: ['low', 'high'] }, { upstream_validates: true })).toEqual([
      'Model default',
      'low',
      'high',
    ]);
  });

  it('offers On when one model turns on with a default effort and another with a toggle', () => {
    expect(
      labels({ effort_levels: ['low', 'high'] }, { thinking_toggle: 'enable_thinking' })
    ).toEqual(['Model default', 'On']);
  });

  it('offers no On when a model has no way to turn reasoning on', () => {
    expect(labels({ effort_flags: { low: 'l' } }, { thinking_toggle: 'enable_thinking' })).toEqual([
      'Model default',
    ]);
  });

  it('offers no Off when any model always reasons', () => {
    expect(
      labels({ always_on: true, upstream_validates: true }, { upstream_validates: true })
    ).toEqual(['Model default', 'On']);
  });

  it('drops the budget when the models share no budget range', () => {
    expect(
      reasoningChoices([
        { budget: { field: 'b', maximum: 512 } },
        { budget: { field: 'b', minimum: 1024 } },
      ])?.budget
    ).toBeUndefined();
  });

  it('drops the budget unless every model has one', () => {
    expect(
      reasoningChoices([{ budget: { field: 'b', maximum: 8192 } }, { effort_levels: [] }])?.budget
    ).toBeUndefined();
  });
});
