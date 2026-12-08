// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useWorkspaceMembers } from '@studio/api/entity-store/useWorkspaceMembers';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { WorkspaceMembersRoute } from '@studio/routes/WorkspaceMembersRoute';
import { act, renderRoute, screen } from '@studio/tests/util/render';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/api/entity-store/useWorkspaceMembers', () => ({ useWorkspaceMembers: vi.fn() }));
vi.mock('@studio/components/dataViews/MembersDataView', () => ({ MembersDataView: () => null }));
vi.mock('@studio/routes/WorkspaceMembersRoute/WorkspaceMemberModal', () => ({
  WorkspaceMemberModal: ({ open, mode }: { open: boolean; mode: string }) =>
    open ? <div data-testid="member-modal">{mode}</div> : null,
}));

const mockMembers = (isForbidden: boolean) =>
  vi.mocked(useWorkspaceMembers).mockReturnValue({
    data: { data: [] },
    isForbidden,
  } as unknown as ReturnType<typeof useWorkspaceMembers>);

const enabledIds = () =>
  (vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [])
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const renderPage = () =>
  renderRoute(undefined, {
    history: '/workspaces/default/members',
    routes: [{ path: ROUTES.workspace.members, element: <WorkspaceMembersRoute /> }],
  });

describe('WorkspaceMembersRoute', () => {
  it('offers Add member in the palette, opening the add modal', async () => {
    mockMembers(false);
    renderPage();
    await screen.findByRole('button', { name: 'Add Member' });

    expect(enabledIds()).toEqual(['create']);

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    act(() => actions.find((a) => a.id === 'create')!.perform());

    expect(await screen.findByTestId('member-modal')).toHaveTextContent('add');
  });

  it('withholds Add member without read access, like the header button', async () => {
    mockMembers(true);
    renderPage();
    await screen.findByText('Members & Access');

    expect(screen.queryByRole('button', { name: 'Add Member' })).not.toBeInTheDocument();
    expect(enabledIds()).toEqual([]);
  });
});
