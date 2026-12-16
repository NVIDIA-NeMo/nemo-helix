// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { agentsListAgents } from '@nemo/sdk/generated/agents/agents';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { useCommandRegistryState } from '@studio/components/CommandPalette/hooks';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import type { RecentEntry } from '@studio/components/CommandPalette/recents';
import { PluginContext } from '@studio/plugins/PluginContext';
import type { LoadedPlugin } from '@studio/plugins/types';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { fireEvent, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import { COMMAND_PALETTE_RECENTS_KEY_PREFIX } from '@studio/util/localStorage';
import type { FC } from 'react';

vi.mock('@nemo/sdk/generated/agents/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/agents/agents')>()),
  agentsListAgents: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/platform/models', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/models')>()),
  modelsListModels: vi.fn().mockResolvedValue({ data: [] }),
}));
vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>()),
  filesListFilesets: vi.fn().mockResolvedValue({ data: [] }),
}));
vi.mock('@nemo/sdk/generated/platform/jobs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/jobs')>()),
  jobsListJobs: vi.fn().mockResolvedValue({ data: [] }),
}));

const WORKSPACE = 'test-workspace';
const pageAction = vi.fn();

const Page: FC = () => {
  usePageCommands([
    { id: 'thing', title: 'Rebuild the thing', shortcut: ['x'], perform: pageAction },
    { id: 'hidden', title: 'Not offered', enabled: false, perform: pageAction },
  ]);
  const { commands } = useCommandRegistryState();
  return (
    <>
      <LocationDisplay />
      <output data-testid="command-ids">{commands.map((command) => command.id).join(' ')}</output>
    </>
  );
};

const examplePlugin: LoadedPlugin = {
  name: 'example',
  Root: () => null,
  navItems: () => [],
  commands: (workspaceId) => [
    { id: 'demo', label: 'Open plugin demo', href: `/workspaces/${workspaceId}/plugin/demo` },
  ],
};

const renderPalette = ({ workspaceNav = true } = {}) => {
  const element = (
    <PluginContext.Provider
      value={{
        plugins: [examplePlugin],
        installedNames: new Set(['example']),
        failed: [],
        isLoaded: true,
        isError: false,
      }}
    >
      <CommandPaletteRoot workspaceNav={workspaceNav}>
        <Page />
      </CommandPaletteRoot>
    </PluginContext.Provider>
  );
  return renderRoute(element, {
    history: `/workspaces/${WORKSPACE}/jobs`,
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
};

const openPalette = async () => {
  await screen.findByTestId(LOCATION_DISPLAY_TEST_ID);
  fireEvent.keyDown(document.body, { key: 'k', ctrlKey: true });
  return screen.findByRole('combobox');
};

const closePalette = async () => {
  fireEvent.keyDown(document.body, { key: 'k', ctrlKey: true });
  await waitFor(() => expect(screen.queryByRole('combobox')).not.toBeInTheDocument());
};

const location = () => screen.getByTestId(LOCATION_DISPLAY_TEST_ID).textContent;

const RECENTS_KEY = `${COMMAND_PALETTE_RECENTS_KEY_PREFIX}:${WORKSPACE}`;
const saveRecents = (entries: RecentEntry[]) =>
  window.localStorage.setItem(RECENTS_KEY, JSON.stringify(entries));
const savedRecents = (): unknown => JSON.parse(window.localStorage.getItem(RECENTS_KEY) ?? '[]');

describe('CommandPalette', () => {
  beforeEach(() => {
    window.localStorage.clear();
    pageAction.mockClear();
    vi.mocked(agentsListAgents).mockReset();
  });

  it('lists page actions under Current page, skipping disabled ones', async () => {
    renderPalette();
    await openPalette();
    const section = await screen.findByRole('group', { name: 'Current page' });
    expect(within(section).getByRole('option', { name: /Rebuild the thing/ })).toBeVisible();
    expect(screen.queryByRole('option', { name: /Not offered/ })).not.toBeInTheDocument();
    fireEvent.click(within(section).getByRole('option', { name: /Rebuild the thing/ }));
    expect(pageAction).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole('combobox')).not.toBeInTheDocument());
  });

  it('leaves plugin commands out while the side nav is hidden', async () => {
    renderPalette({ workspaceNav: false });
    await openPalette();
    await screen.findByRole('option', { name: /Rebuild the thing/ });
    expect(screen.queryByRole('option', { name: /Open plugin demo/ })).not.toBeInTheDocument();
    await closePalette();
  });

  it('lists plugin commands under Actions and navigates to their href', async () => {
    renderPalette();
    await openPalette();
    fireEvent.click(await screen.findByRole('option', { name: /Open plugin demo/ }));
    await waitFor(() => expect(location()).toBe(`/workspaces/${WORKSPACE}/plugin/demo`));
  });

  it('ids plugin commands like their nav items, plugin name then a colon', async () => {
    renderPalette();
    await waitFor(() =>
      expect(screen.getByTestId('command-ids').textContent?.split(' ')).toContain(
        'plugin.example:demo'
      )
    );
  });

  it('does not call any API while filtering commands', async () => {
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: 'support' } });
    await screen.findByText('No matching commands');
    expect(agentsListAgents).not.toHaveBeenCalled();
    await closePalette();
  });

  it('autocompletes "/" to a resource type with Tab, then searches only that type', async () => {
    vi.mocked(agentsListAgents).mockResolvedValue({ data: [{ name: 'support-bot' }] } as never);
    renderPalette();
    const input = await openPalette();

    fireEvent.change(input, { target: { value: '/' } });
    const types = await screen.findByRole('group', { name: 'Search resources' });
    expect(
      within(types)
        .getAllByRole('option')
        .map((o) => o.textContent)
    ).toEqual(
      expect.arrayContaining([expect.stringContaining('Agents'), expect.stringContaining('Jobs')])
    );

    fireEvent.change(input, { target: { value: '/ag' } });
    await waitFor(() => expect(within(types).getAllByRole('option')).toHaveLength(1));
    fireEvent.keyDown(input, { key: 'Tab' });

    await waitFor(() => expect(input).toHaveValue(''));
    expect(input).toHaveAttribute('placeholder', expect.stringContaining('Search agents'));
    fireEvent.change(input, { target: { value: 'supp' } });

    const result = await screen.findByRole('option', { name: /support-bot/ });
    await waitFor(() =>
      expect(agentsListAgents).toHaveBeenLastCalledWith(
        WORKSPACE,
        expect.objectContaining({ filter: { name: { $like: 'supp' } } }),
        expect.anything()
      )
    );
    fireEvent.click(result);
    await waitFor(() => expect(location()).toBe(getAgentDetailRoute(WORKSPACE, 'support-bot')));
  });

  it('lists results newest-updated first and shows when each was updated', async () => {
    const updatedAt = new Date(Date.now() - 5 * 60_000).toISOString();
    vi.mocked(agentsListAgents).mockResolvedValue({
      data: [{ name: 'agent-1a2b', updated_at: updatedAt }, { name: 'no-timestamp' }],
    } as never);
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: '/agents ' } });

    const result = await screen.findByRole('option', { name: /agent-1a2b/ });
    const time = within(result).getByText('5 min ago');
    expect(time.tagName).toBe('TIME');
    expect(time).toHaveAttribute('dateTime', updatedAt);
    const other = screen.getByRole('option', { name: /no-timestamp/ });
    expect(other.querySelector('time')).toBeNull();
    expect(agentsListAgents).toHaveBeenLastCalledWith(
      WORKSPACE,
      expect.objectContaining({ sort: '-updated_at' }),
      expect.anything()
    );
    await closePalette();
  });

  it('starts empty after closing with the Ctrl+K toggle', async () => {
    vi.mocked(agentsListAgents).mockResolvedValue({ data: [] } as never);
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: '/agents supp' } });
    await waitFor(() => expect(input).toHaveValue('supp'));
    await closePalette();

    const reopened = await openPalette();
    expect(reopened).toHaveValue('');
    expect(reopened).toHaveAttribute('placeholder', expect.stringContaining('Search or jump'));
    await closePalette();
  });

  it("doesn't show the last type's results while another type loads", async () => {
    vi.mocked(agentsListAgents).mockResolvedValue({ data: [{ name: 'support-bot' }] } as never);
    vi.mocked(modelsListModels).mockReturnValueOnce(new Promise(() => {}) as never);
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: '/agents ' } });
    await screen.findByRole('option', { name: /support-bot/ });

    fireEvent.keyDown(input, { key: 'Backspace' });
    await waitFor(() => expect(input).toHaveValue('/agents'));
    fireEvent.change(input, { target: { value: '/models ' } });

    await waitFor(() =>
      expect(screen.getByRole('listbox')).toHaveAttribute('data-empty-message', 'Searching…')
    );
    expect(screen.queryByRole('option', { name: /support-bot/ })).not.toBeInTheDocument();
    await closePalette();
  });

  it('keeps the palette open when a type is picked from the list', async () => {
    vi.mocked(agentsListAgents).mockResolvedValue({ data: [] } as never);
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: '/' } });
    fireEvent.click(await screen.findByRole('option', { name: /Agents/ }));

    // KUI draws the empty state from this attribute (CSS content), not as text in the DOM.
    await waitFor(() => expect(screen.queryByRole('group')).not.toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByRole('listbox')).toHaveAttribute(
        'data-empty-message',
        'No agents in this workspace'
      )
    );
    expect(input).toHaveValue('');
    await closePalette();
  });

  it('scopes straight away from "/agents term", and Backspace steps back out', async () => {
    vi.mocked(agentsListAgents).mockResolvedValue({ data: [{ name: 'support-bot' }] } as never);
    renderPalette();
    const input = await openPalette();
    fireEvent.change(input, { target: { value: '/agent supp' } });

    await waitFor(() => expect(input).toHaveValue('supp'));
    await screen.findByRole('option', { name: /support-bot/ });

    fireEvent.change(input, { target: { value: '' } });
    fireEvent.keyDown(input, { key: 'Backspace' });
    await waitFor(() => expect(input).toHaveValue('/agents'));
    expect(await screen.findByRole('group', { name: 'Search resources' })).toBeVisible();
    await closePalette();
  });

  it('shows what was picked under Recent before anything is typed', async () => {
    vi.spyOn(window, 'open').mockReturnValue(null);
    renderPalette();
    await openPalette();
    fireEvent.click(await screen.findByRole('option', { name: /Open documentation/ }));
    await waitFor(() => expect(screen.queryByRole('combobox')).not.toBeInTheDocument());

    const input = await openPalette();
    const recent = await screen.findByRole('group', { name: 'Recent' });
    expect(within(recent).getByRole('option', { name: /Open documentation/ })).toBeVisible();

    fireEvent.change(input, { target: { value: 'docs' } });
    await waitFor(() =>
      expect(screen.queryByRole('group', { name: 'Recent' })).not.toBeInTheDocument()
    );
    await closePalette();
  });

  it("leaves page actions out of Recent, since another page may reuse the action's id", async () => {
    saveRecents([{ id: 'page.thing', title: 'Rebuild the other thing' }]);
    renderPalette();
    await openPalette();
    fireEvent.click(await screen.findByRole('option', { name: /Rebuild the thing/ }));
    await waitFor(() => expect(screen.queryByRole('combobox')).not.toBeInTheDocument());

    await openPalette();
    await screen.findByRole('group', { name: 'Current page' });
    expect(screen.queryByRole('group', { name: 'Recent' })).not.toBeInTheDocument();
    expect(savedRecents()).toEqual([{ id: 'page.thing', title: 'Rebuild the other thing' }]);
    await closePalette();
  });

  it("hides Recent and records nothing while the workspace's nav is hidden", async () => {
    vi.spyOn(window, 'open').mockReturnValue(null);
    saveRecents([{ id: 'nav.jobs', title: 'Jobs', path: `/workspaces/${WORKSPACE}/jobs` }]);
    renderPalette({ workspaceNav: false });
    await openPalette();
    fireEvent.click(await screen.findByRole('option', { name: /Open documentation/ }));
    await waitFor(() => expect(screen.queryByRole('combobox')).not.toBeInTheDocument());

    await openPalette();
    await screen.findByRole('option', { name: /Open documentation/ });
    expect(screen.queryByRole('group', { name: 'Recent' })).not.toBeInTheDocument();
    expect(savedRecents()).toHaveLength(1);
    await closePalette();
  });

  it("drops a saved workspace switch once that workspace's command is gone", async () => {
    saveRecents([
      { id: 'workspace.gone', title: 'Switch to gone', path: '/workspaces/gone' },
      { id: 'nav.jobs', title: 'Jobs', path: `/workspaces/${WORKSPACE}/jobs` },
    ]);
    renderPalette();
    await openPalette();
    const recent = await screen.findByRole('group', { name: 'Recent' });
    expect(within(recent).getByRole('option', { name: /Jobs/ })).toBeVisible();
    expect(
      within(recent).queryByRole('option', { name: /Switch to gone/ })
    ).not.toBeInTheDocument();
    await closePalette();
  });
});
