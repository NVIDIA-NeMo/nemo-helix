// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ReasoningSelect,
  reasoningOptions,
} from '@nemo/common/src/components/ReasoningSelect/ReasoningSelect';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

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

describe('ReasoningSelect', () => {
  it('reports the picked effort', async () => {
    const onChange = vi.fn();
    render(<ReasoningSelect controls={{ effort_levels: ['low', 'high'] }} onChange={onChange} />);

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'high' }));

    expect(onChange).toHaveBeenCalledWith({ effort: 'high' });
  });

  it('reports no setting when Model default is picked back', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        controls={{ thinking_toggle: 'enable_thinking' }}
        value={{ enabled: false }}
        onChange={onChange}
      />
    );

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Model default' }));

    expect(onChange).toHaveBeenCalledWith(undefined);
  });

  it('is left out when the model has no known reasoning controls', () => {
    render(<ReasoningSelect onChange={vi.fn()} />);

    expect(screen.queryByRole('combobox', { name: /Reasoning/ })).not.toBeInTheDocument();
  });

  it('is left out when the model has nothing to choose', () => {
    render(<ReasoningSelect controls={{ always_on: true }} onChange={vi.fn()} />);

    expect(screen.queryByRole('combobox', { name: /Reasoning/ })).not.toBeInTheDocument();
  });

  it('is disabled while the model loads', () => {
    render(<ReasoningSelect loading onChange={vi.fn()} />);

    expect(screen.getByRole('combobox', { name: /Reasoning/ })).toBeDisabled();
  });
});

describe('ReasoningSelect token cap', () => {
  const budget = { field: 'reasoning_budget', minimum: 1024, maximum: 8192 };
  const capInput = () => screen.getByRole('spinbutton', { name: 'Max Reasoning Tokens' });

  it('is left out for a model without a budget field', () => {
    render(<ReasoningSelect controls={{ effort_levels: ['low'] }} onChange={vi.fn()} />);

    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
  });

  it('is the only control for a model that has a budget and nothing else', () => {
    render(<ReasoningSelect controls={{ budget }} onChange={vi.fn()} />);

    expect(capInput()).toBeEnabled();
    expect(screen.queryByRole('combobox', { name: /Reasoning/ })).not.toBeInTheDocument();
  });

  it('adds the typed cap to the current setting', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        controls={{ effort_levels: ['low'], budget }}
        value={{ effort: 'low' }}
        onChange={onChange}
      />
    );

    await userEvent.type(capInput(), '2');

    expect(onChange).toHaveBeenLastCalledWith({ effort: 'low', max_tokens: 2 });
  });

  it('clamps the cap to the model bounds on blur', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect controls={{ budget }} value={{ max_tokens: 20 }} onChange={onChange} />
    );

    await userEvent.click(capInput());
    await userEvent.tab();

    expect(onChange).toHaveBeenLastCalledWith({ max_tokens: 1024 });
  });

  it('reports no setting when the cap is cleared and nothing else is set', async () => {
    const onChange = vi.fn();
    render(<ReasoningSelect controls={{ budget }} value={{ max_tokens: 2 }} onChange={onChange} />);

    await userEvent.clear(capInput());

    expect(onChange).toHaveBeenLastCalledWith(undefined);
  });

  it('keeps the cap when an effort is picked and drops it for Off', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        controls={{ thinking_toggle: 'enable_thinking', budget }}
        value={{ max_tokens: 2048 }}
        onChange={onChange}
      />
    );

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'On' }));
    expect(onChange).toHaveBeenLastCalledWith({ enabled: true, max_tokens: 2048 });

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Off' }));
    expect(onChange).toHaveBeenLastCalledWith({ enabled: false });
  });

  it('is hidden while reasoning is off', () => {
    render(
      <ReasoningSelect
        controls={{ thinking_toggle: 'enable_thinking', budget }}
        value={{ enabled: false }}
        onChange={vi.fn()}
      />
    );

    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
  });
});
