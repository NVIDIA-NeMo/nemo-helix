// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ReasoningSelect,
  reasoningOptions,
} from '@nemo/common/src/components/ModelSelectV2/ReasoningSelect';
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

  it('maps each option to the gateway reasoning setting', () => {
    expect(reasoningOptions({ effort_levels: ['low'] }).map((option) => option.setting)).toEqual([
      undefined,
      { enabled: false },
      { effort: 'low' },
    ]);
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

  it('is disabled with an explanation when the model has no known reasoning controls', () => {
    render(<ReasoningSelect onChange={vi.fn()} />);

    expect(screen.getByRole('combobox', { name: /Reasoning/ })).toBeDisabled();
    expect(screen.getByText('This model has no known reasoning settings.')).toBeInTheDocument();
  });

  it('is disabled without an explanation while the model loads', () => {
    render(<ReasoningSelect loading onChange={vi.fn()} />);

    expect(screen.getByRole('combobox', { name: /Reasoning/ })).toBeDisabled();
    expect(
      screen.queryByText('This model has no known reasoning settings.')
    ).not.toBeInTheDocument();
  });
});
