// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  TerminalTranscript,
  toTerminalLines,
} from '@nemo/common/src/components/TerminalTranscript';
import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

describe('toTerminalLines', () => {
  it('splits text into one line per row and drops trailing blank lines', () => {
    expect(toTerminalLines('one\r\ntwo\n\nthree\n\n', 'output')).toEqual([
      { kind: 'output', text: 'one' },
      { kind: 'output', text: 'two' },
      { kind: 'output', text: '' },
      { kind: 'output', text: 'three' },
    ]);
  });

  it('returns no lines for empty text', () => {
    expect(toTerminalLines('\n', 'danger')).toEqual([]);
  });
});

describe('TerminalTranscript', () => {
  it('renders each line in a named, focusable log', () => {
    render(
      <TerminalTranscript
        aria-label="Build output"
        lines={[
          { kind: 'command', text: 'pnpm build' },
          { kind: 'danger', text: 'Error: build failed' },
        ]}
      />
    );

    const log = screen.getByRole('log', { name: 'Build output' });
    expect(log).toHaveAttribute('tabindex', '0');
    expect(screen.getByText('pnpm build')).toHaveClass('nv-terminal-line--kind-command');
    expect(screen.getByText('Error: build failed')).toHaveClass('nv-terminal-line--kind-danger');
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('copies its copy text', async () => {
    const user = userEvent.setup();
    render(
      <MockToastProvider>
        <TerminalTranscript
          aria-label="Terminal"
          copyLabel="Copy command"
          copyText="ls -la"
          lines={[{ kind: 'command', text: 'ls -la' }]}
        />
      </MockToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Copy command' }));

    expect(await navigator.clipboard.readText()).toBe('ls -la');
  });
});
