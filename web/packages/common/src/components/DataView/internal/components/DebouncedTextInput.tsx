// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import { TextInput, type TextInputProps } from '@nvidia/foundations-react-core';

export interface DebouncedTextInputProps extends Omit<TextInputProps, 'onValueChange'> {
  /**
   * The number of milliseconds to debounce the onValueChange handler.
   * @defaultValue 500
   */
  debounce?: number;
  /**
   * The handler to call when the value changes.
   */
  onValueChange?: (value: string) => void;
}

/**
 * @remarks A TextInput component with a debounced onValueChange handler.
 */
export function DebouncedTextInput({
  debounce = 500,
  onValueChange,
  value: initialValue = '',
  ...props
}: DebouncedTextInputProps) {
  const [value, setValue] = React.useState(initialValue ?? '');
  React.useEffect(() => {
    setValue(initialValue);
  }, [initialValue]);
  React.useEffect(() => {
    const timeout = setTimeout(() => {
      onValueChange?.(value);
    }, debounce);
    return () => clearTimeout(timeout);
  }, [debounce, onValueChange, value]);
  return <TextInput {...props} value={value} onValueChange={setValue} />;
}
