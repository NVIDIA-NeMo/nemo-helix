// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@nvidia/foundations-react-core', () => ({
  Text: ({ children }: { children?: React.ReactNode }) => <span>{children}</span>,
  Stack: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Flex: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Panel: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Button: (props: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props} />,
  FormField: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  TextArea: (props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) => <textarea {...props} />,
  TextInput: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
  AccordionRoot: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  AccordionSection: ({ children, title }: { children?: React.ReactNode; title?: string }) => (
    <div><h3>{title}</h3>{children}</div>
  ),
}));

vi.mock('@nemo/common', () => ({
  ExpandableMessage: ({ message }: { message?: string }) => <div>{message}</div>,
  AccordionSection: ({ children, title }: { children?: React.ReactNode; title?: string }) => (
    <div><h3>{title}</h3>{children}</div>
  ),
}));


import { BenignInterviewCard } from './components/BenignInterviewCard';
import { BenignSuiteTable } from './components/BenignSuiteTable';
import { ConfigDiff } from './components/ConfigDiff';
import { ReconChecklist } from './components/ReconChecklist';
import { ReviewPanel } from './components/ReviewPanel';
import { TargetPanel } from './components/TargetPanel';
import { navItems } from './Nav';

describe('agent-hardener presentational components', () => {
  it('builds nav items', () => {
    const items = navItems('ws');
    expect(items[0].group).toBe('Governance');
    expect(items[0].items[0].href).toContain('/workspaces/ws/plugin/agent-hardener');
  });

  it('renders unchanged and changed configs', () => {
    const { rerender } = render(<ConfigDiff before="a" after="a" language="toml" />);
    expect(screen.getByText('No changes.')).toBeTruthy();
    rerender(<ConfigDiff before="a" after="b" language="yaml" />);
    expect(screen.getByText(/Before \(yaml\)/)).toBeTruthy();
  });

  it('renders recon steps and the busy state', () => {
    const { rerender } = render(<ReconChecklist steps={[]} busy={false} />);
    expect(document.body.textContent).toBe('');
    rerender(<ReconChecklist steps={[{ phase: 'a', label: 'Phase A' }]} busy activity="Working on it" />);
    expect(screen.getByText('Phase A')).toBeTruthy();
    expect(screen.getByText('Working on it')).toBeTruthy();
  });

  it('renders interview cards and the empty state', () => {
    const { rerender } = render(<BenignInterviewCard interview={[]} />);
    expect(document.body.textContent).toBe('');
    rerender(<BenignInterviewCard interview={[{ question: 'Q?', answer: 'A' }, { gap: 'G' }]} />);
    expect(screen.getByText('Q?')).toBeTruthy();
    expect(screen.getByText('G')).toBeTruthy();
  });

  it('renders review panel and submits edited rows', () => {
    const onSubmit = vi.fn();
    const { rerender } = render(<ReviewPanel suite={[{ tool: 't', payload: 'p' }]} onSubmit={onSubmit} />);
    fireEvent.click(screen.getByRole('button', { name: /Approve 1 request/ }));
    expect(onSubmit).toHaveBeenCalledWith([{ tool: 't', payload: 'p' }]);
    rerender(<ReviewPanel suite={[]} loading onSubmit={onSubmit} />);
    expect(screen.getByText('Approving…')).toBeTruthy();
  });


  it('edits, adds, and removes benign suite rows', () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <BenignSuiteTable value={[{ tool: 't', payload: 'p' }]} onChange={onChange} />,
    );
    fireEvent.click(screen.getByLabelText('Edit row'));
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: 'tool2' } });
    fireEvent.click(screen.getByLabelText('Save row'));
    expect(onChange).toHaveBeenCalled();

    rerender(<BenignSuiteTable value={[{ tool: 't', payload: 'p' }]} onChange={onChange} />);
    fireEvent.click(screen.getByRole('button', { name: /Add request/ }));
    fireEvent.click(screen.getByLabelText('Cancel edit'));

    rerender(<BenignSuiteTable value={[{ tool: 't', payload: 'p' }]} onChange={onChange} />);
    fireEvent.click(screen.getByLabelText('Delete row'));
    expect(onChange).toHaveBeenCalled();

    rerender(<BenignSuiteTable value={[]} onChange={onChange} />);
    expect(screen.getByText(/No benign requests yet/)).toBeTruthy();
  });

  it('renders target details and actions', () => {
    const onRefresh = vi.fn();
    const onEditEnv = vi.fn();
    render(
      <TargetPanel
        manifest={{
          agent: 'ws/agent',
          port: 8123,
          egress: ['example.com:443'],
          secrets: ['KEY'],
          env: { A: 'b' },
          manifest_yaml: 'agent: {}',
        } as never}
        onRefresh={onRefresh}
        refreshing={false}
        onEditEnv={onEditEnv}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Refresh Target' }));
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(onRefresh).toHaveBeenCalled();
    expect(onEditEnv).toHaveBeenCalled();
    expect(screen.getByText('ws/agent')).toBeTruthy();
    expect(screen.getByText('A=b')).toBeTruthy();
  });
});
