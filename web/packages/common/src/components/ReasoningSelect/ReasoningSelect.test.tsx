// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ReasoningSelect } from '@nemo/common/src/components/ReasoningSelect/ReasoningSelect';
import { reasoningChoices } from '@nemo/common/src/components/ReasoningSelect/utils';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

describe('ReasoningSelect', () => {
  it('reports the picked effort', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ effort_levels: ['low', 'high'] }])}
        onChange={onChange}
      />
    );

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'high' }));

    expect(onChange).toHaveBeenCalledWith({ effort: 'high' });
  });

  it('reports no setting when Model default is picked back', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ thinking_toggle: 'enable_thinking' }])}
        value={{ enabled: false }}
        onChange={onChange}
      />
    );

    await userEvent.click(screen.getByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Model default' }));

    expect(onChange).toHaveBeenCalledWith(undefined);
  });

  it('drops the budget when Model default is picked', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([
          { thinking_toggle: 'enable_thinking', budget: { field: 'b', maximum: 8192 } },
        ])}
        value={{ enabled: true, max_tokens: 2048 }}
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
    render(
      <ReasoningSelect choices={reasoningChoices([{ always_on: true }])} onChange={vi.fn()} />
    );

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
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ effort_levels: ['low'] }])}
        onChange={vi.fn()}
      />
    );

    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
  });

  it('is the only control for a model that has a budget and nothing else', () => {
    render(<ReasoningSelect choices={reasoningChoices([{ budget }])} onChange={vi.fn()} />);

    expect(capInput()).toBeEnabled();
    expect(screen.queryByRole('combobox', { name: /Reasoning/ })).not.toBeInTheDocument();
  });

  it('adds the typed cap to the current setting', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ effort_levels: ['low'], budget }])}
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
      <ReasoningSelect
        choices={reasoningChoices([{ budget }])}
        value={{ max_tokens: 20 }}
        onChange={onChange}
      />
    );

    await userEvent.click(capInput());
    await userEvent.tab();

    expect(onChange).toHaveBeenLastCalledWith({ max_tokens: 1024 });
  });

  it('reports no setting when the cap is cleared and nothing else is set', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ budget }])}
        value={{ max_tokens: 2 }}
        onChange={onChange}
      />
    );

    await userEvent.clear(capInput());

    expect(onChange).toHaveBeenLastCalledWith(undefined);
  });

  it('keeps the cap when an effort is picked and drops it for Off', async () => {
    const onChange = vi.fn();
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ thinking_toggle: 'enable_thinking', budget }])}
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

  it('shows a stored cap above the maximum at the maximum', () => {
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ budget }])}
        value={{ max_tokens: 9000 }}
        onChange={vi.fn()}
      />
    );

    expect(capInput()).toHaveValue(8192);
  });

  it('is hidden while reasoning is off', () => {
    render(
      <ReasoningSelect
        choices={reasoningChoices([{ thinking_toggle: 'enable_thinking', budget }])}
        value={{ enabled: false }}
        onChange={vi.fn()}
      />
    );

    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument();
  });
});
