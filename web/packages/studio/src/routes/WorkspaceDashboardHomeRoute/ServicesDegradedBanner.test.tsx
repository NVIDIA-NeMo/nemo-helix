// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isSelfManagedRuntime } from '@studio/constants/environment';
import {
  START_ALL_SERVICES_COMMAND,
  ServicesDegradedBanner,
} from '@studio/routes/WorkspaceDashboardHomeRoute/ServicesDegradedBanner';
import { render, screen } from '@testing-library/react';

describe('ServicesDegradedBanner', () => {
  it('shows the command to start every service when the platform was started with the CLI', () => {
    render(<ServicesDegradedBanner isSelfManaged />);

    expect(screen.getByText(START_ALL_SERVICES_COMMAND)).toBeInTheDocument();
    expect(screen.queryByText(/administrator/)).not.toBeInTheDocument();
  });

  it('points to an administrator when the platform runs on Kubernetes', () => {
    render(<ServicesDegradedBanner isSelfManaged={false} />);

    expect(screen.getByText(/Contact your administrator/)).toBeInTheDocument();
    expect(screen.queryByText(START_ALL_SERVICES_COMMAND)).not.toBeInTheDocument();
  });
});

describe('isSelfManagedRuntime', () => {
  it.each([
    ['docker', true],
    ['none', true],
    [undefined, true],
    ['kubernetes', false],
    ['KUBERNETES', false],
  ])('%s -> %s', (runtime, expected) => {
    expect(isSelfManagedRuntime(runtime)).toBe(expected);
  });
});
