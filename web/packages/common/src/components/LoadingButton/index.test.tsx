// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { render, screen } from '@testing-library/react';

describe('LoadingButton', () => {
  it('renders children when not loading', () => {
    render(<LoadingButton>Click me</LoadingButton>);
    expect(screen.getByText('Click me')).toBeInTheDocument();
  });

  it('keeps children visible while loading', () => {
    render(<LoadingButton loading>Loading...</LoadingButton>);
    expect(screen.getByRole('button', { name: 'Loading...' })).toBeInTheDocument();
  });

  it('marks the button busy when loading', () => {
    render(<LoadingButton loading>Click me</LoadingButton>);
    expect(screen.getByRole('button')).toHaveAttribute('aria-busy', 'true');
  });
});
