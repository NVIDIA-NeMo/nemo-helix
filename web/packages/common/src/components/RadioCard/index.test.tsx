// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RadioCard } from '@nemo/common/src/components/RadioCard/index';
import { RadioGroupRoot } from '@nvidia/foundations-react-core';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const renderGroup = (onValueChange: () => void, showIndicator?: boolean) => {
  render(
    <RadioGroupRoot name="test-group" value="a" onValueChange={onValueChange}>
      <RadioCard value="a" label="Option A" description="First" showIndicator={showIndicator} />
      <RadioCard value="b" label="Option B" description="Second" showIndicator={showIndicator} />
    </RadioGroupRoot>
  );
};

describe('RadioCard', () => {
  it('Renders a radio per card with its label and description by default', () => {
    renderGroup(vi.fn());

    expect(screen.getAllByRole('radio')).toHaveLength(2);
    expect(screen.getByRole('radio', { name: 'Option A' })).toBeChecked();
    expect(screen.getByText('First')).toBeInTheDocument();
  });

  it('Keeps the radio input queryable and operable when showIndicator is false', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    renderGroup(onValueChange, false);

    const optionB = screen.getByRole('radio', { name: 'Option B' });
    expect(optionB).toBeInTheDocument();
    expect(optionB).not.toBeChecked();

    await user.click(screen.getByText('Option B'));

    expect(onValueChange).toHaveBeenCalledWith('b');
  });

  it('Selects the option when the description, not just the radio, is clicked', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    renderGroup(onValueChange);

    await user.click(screen.getByText('Second'));

    expect(onValueChange).toHaveBeenCalledWith('b');
  });

  it('Takes the radio name from the group so arrow keys move between cards', () => {
    renderGroup(vi.fn());

    expect(screen.getByRole('radio', { name: 'Option B' })).toHaveAttribute('name', 'test-group');
  });

  it('Gives each card a unique label id when two groups share option values', () => {
    render(
      <>
        <RadioGroupRoot name="first" value="a">
          <RadioCard value="a" label="First A" />
        </RadioGroupRoot>
        <RadioGroupRoot name="second" value="a">
          <RadioCard value="a" label="Second A" />
        </RadioGroupRoot>
      </>
    );

    expect(screen.getByRole('radio', { name: 'First A' })).toBeChecked();
    expect(screen.getByRole('radio', { name: 'Second A' })).toBeChecked();
    expect(screen.getByText('First A').id).not.toBe(screen.getByText('Second A').id);
  });

  it('Disables the radio when the group is disabled', () => {
    render(
      <RadioGroupRoot name="disabled-group" value="a" disabled>
        <RadioCard value="a" label="Option A" />
      </RadioGroupRoot>
    );

    expect(screen.getByRole('radio', { name: 'Option A' })).toBeDisabled();
  });

  it('Calls the deprecated per-card onValueChange as well as the group handler', async () => {
    const user = userEvent.setup();
    const groupOnValueChange = vi.fn();
    const cardOnValueChange = vi.fn();
    render(
      <RadioGroupRoot name="legacy-group" value="a" onValueChange={groupOnValueChange}>
        <RadioCard value="a" label="Option A" />
        <RadioCard
          value="b"
          label="Option B"
          attributes={{ RadioGroupInput: { value: 'b', onValueChange: cardOnValueChange } }}
        />
      </RadioGroupRoot>
    );

    await user.click(screen.getByText('Option B'));

    expect(cardOnValueChange).toHaveBeenCalledWith('b');
    expect(groupOnValueChange).toHaveBeenCalledWith('b');
  });
});
