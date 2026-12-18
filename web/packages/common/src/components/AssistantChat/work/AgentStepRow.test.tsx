// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AgentStepRow } from '@nemo/common/src/components/AssistantChat/work/AgentStepRow';
import { render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';

const renderRow = (props: ComponentProps<typeof AgentStepRow>) => {
  render(<AgentStepRow {...props} />);
  return screen.getByTestId('nv-collapsible-trigger');
};

describe('AgentStepRow', () => {
  it.each([
    { props: { running: true }, title: 'Model nemotron is thinking' },
    { props: { durationMs: 340 }, title: 'Model nemotron thought · 340ms' },
    { props: { durationMs: 42_400, failed: true }, title: 'Model nemotron thought · 42sFailed' },
    {
      props: { failed: true, errorType: 'RateLimitError', httpStatus: 429 },
      title: 'Model nemotron thoughtFailed (RateLimitError, HTTP 429)',
    },
    { props: { failed: true, httpStatus: 503 }, title: 'Model nemotron thoughtFailed (HTTP 503)' },
  ])('titles a model step by its model: $title', ({ props, title }) => {
    expect(renderRow({ kind: 'model', name: 'nemotron', ...props })).toHaveTextContent(title);
  });

  it.each([
    { props: { running: true, durationMs: 340 }, title: 'Using lookup' },
    { props: { durationMs: 65_600 }, title: 'Used lookup · 1m 6s' },
    { props: { name: 'Bash' }, title: 'Used Run command' },
  ])('titles a tool step by its tool: $title', ({ props, title }) => {
    expect(renderRow({ kind: 'tool', name: 'lookup', ...props })).toHaveTextContent(title);
  });

  it('never expands', () => {
    expect(renderRow({ kind: 'tool', name: 'lookup', failed: true })).toHaveAttribute(
      'aria-disabled',
      'true'
    );
  });
});
