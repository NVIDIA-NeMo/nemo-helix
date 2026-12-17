// @vitest-environment jsdom
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';

const shell = vi.hoisted(() => ({
  configureClient: vi.fn(),
  breadcrumbs: { set: vi.fn() },
  notifications: { notify: vi.fn() },
}));

vi.mock('@agent-hardener/api/fetcher', () => ({ configureClient: shell.configureClient }));
vi.mock('@agent-hardener/routes/AgentHardenerManifestDetailRoute', () => ({
  AgentHardenerManifestDetailRoute: () => <div>manifest detail route</div>,
}));
vi.mock('@agent-hardener/routes/AgentHardenerManifestListRoute', () => ({
  AgentHardenerManifestListRoute: () => <div>manifest list route</div>,
}));
vi.mock('@agent-hardener/routes/AgentHardenerRunDetailsRoute', () => ({
  AgentHardenerRunDetailsRoute: () => <div>run details route</div>,
}));
vi.mock('@agent-hardener/routes/AgentHardenerRunListRoute', () => ({
  AgentHardenerRunListRoute: () => <div>run list route</div>,
}));
vi.mock('@agent-hardener/routes/NewAgentHardenerManifestRoute', () => ({
  NewAgentHardenerManifestRoute: () => <div>new manifest route</div>,
}));

import {
  HostProvider,
  useBreadcrumbs,
  useHost,
  useNotify,
  useToast,
  useWorkspace,
} from './host';
import { Root } from './Root';
import { tint } from './theme';

const host = {
  workspaceId: 'ws',
  apiBaseUrl: 'http://platform',
  auth: { getAccessToken: vi.fn(() => 'token') },
  notifications: shell.notifications,
  breadcrumbs: shell.breadcrumbs,
} as never;

const HookProbe = ({ items }: { items?: Array<{ href?: string; slotLabel: ReactNode }> }) => {
  const workspace = useWorkspace();
  const notify = useNotify();
  const toast = useToast();
  useBreadcrumbs(items ? { items } : undefined);
  return (
    <div>
      <span>{workspace}</span>
      <button onClick={() => notify('notified', 'info')}>notify</button>
      <button onClick={() => toast.success('ok')}>success</button>
      <button onClick={() => toast.error('bad')}>error</button>
      <button onClick={() => toast.info('note')}>info</button>
      <button onClick={() => toast.warning('warn')}>warning</button>
    </div>
  );
};

describe('host shell', () => {
  it('provides host hooks, notifications, and breadcrumbs', () => {
    const { rerender } = render(
      <HostProvider host={host}>
        <HookProbe items={[{ href: '/a', slotLabel: 'A' }, { slotLabel: 4 }]} />
      </HostProvider>
    );
    expect(screen.getByText('ws')).toBeTruthy();
    expect(shell.breadcrumbs.set).toHaveBeenCalledWith([{ href: '/a', label: 'A' }]);
    fireEvent.click(screen.getByText('notify'));
    fireEvent.click(screen.getByText('success'));
    fireEvent.click(screen.getByText('error'));
    fireEvent.click(screen.getByText('info'));
    fireEvent.click(screen.getByText('warning'));
    expect(shell.notifications.notify).toHaveBeenCalledTimes(5);

    rerender(
      <HostProvider host={host}>
        <HookProbe />
      </HostProvider>
    );
    expect(shell.breadcrumbs.set).toHaveBeenCalledWith([]);
  });

  it('fails clearly outside the plugin root', () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(() => renderHook(() => useHost())).toThrow(/must be used within/);
    spy.mockRestore();
  });

  it('renders the configured route tree and configures the generated client', () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <Root host={host} />
      </MemoryRouter>
    );
    expect(shell.configureClient).toHaveBeenCalledWith({
      getAccessToken: (host as unknown as { auth: { getAccessToken: () => string } }).auth.getAccessToken,
      baseUrl: 'http://platform',
    });
    expect(screen.getByText('run list route')).toBeTruthy();
  });

  it('builds a theme tint', () => {
    expect(tint('red')).toBe('color-mix(in srgb, red 12%, transparent)');
    expect(tint('red', 40)).toBe('color-mix(in srgb, red 40%, transparent)');
  });
});
