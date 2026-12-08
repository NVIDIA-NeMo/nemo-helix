// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExperimentTypeBadge } from '@studio/components/ExperimentTypeBadge';
import { render, screen } from '@studio/tests/util/render';

describe('ExperimentTypeBadge', () => {
  it.each([
    ['model', 'Model'],
    ['agent', 'Agent'],
  ] as const)('labels a %s experiment', (type, label) => {
    render(<ExperimentTypeBadge type={type} />);
    expect(screen.getByText(label)).toBeVisible();
  });

  it.each([null, undefined])('renders nothing for an untyped experiment (%s)', (type) => {
    render(<ExperimentTypeBadge type={type} />);
    expect(screen.queryByText(/^(Model|Agent)$/)).not.toBeInTheDocument();
  });
});
