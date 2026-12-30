// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DebouncedTextInput } from '@nemo/common/src/components/DataView';
import { act, fireEvent, render, screen } from '@testing-library/react';

const DEBOUNCE_MS = 200;

const advance = (ms: number) => {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
};

describe('DebouncedTextInput', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('does not call onValueChange before the user types', () => {
    const onValueChange = vi.fn();
    render(
      <DebouncedTextInput debounce={DEBOUNCE_MS} onValueChange={onValueChange} value="initial" />
    );

    advance(DEBOUNCE_MS * 2);

    expect(onValueChange).not.toHaveBeenCalled();
  });

  it('does not call onValueChange when the value prop changes before the user types', () => {
    const onValueChange = vi.fn();
    const { rerender } = render(
      <DebouncedTextInput debounce={DEBOUNCE_MS} onValueChange={onValueChange} value="first" />
    );

    rerender(
      <DebouncedTextInput debounce={DEBOUNCE_MS} onValueChange={onValueChange} value="second" />
    );
    advance(DEBOUNCE_MS * 2);

    expect(screen.getByRole('textbox')).toHaveValue('second');
    expect(onValueChange).not.toHaveBeenCalled();
  });

  it('calls onValueChange once with the last value after the debounce', () => {
    const onValueChange = vi.fn();
    render(<DebouncedTextInput debounce={DEBOUNCE_MS} onValueChange={onValueChange} />);

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'a' } });
    advance(DEBOUNCE_MS / 2);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'ab' } });
    advance(DEBOUNCE_MS - 1);
    expect(onValueChange).not.toHaveBeenCalled();

    advance(1);
    expect(onValueChange).toHaveBeenCalledTimes(1);
    expect(onValueChange).toHaveBeenCalledWith('ab', expect.anything());
  });
});
