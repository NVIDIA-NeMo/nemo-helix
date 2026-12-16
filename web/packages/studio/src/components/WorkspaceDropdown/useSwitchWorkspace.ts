// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useRecentWorkspaces } from '@studio/components/WorkspaceDropdown/useRecentWorkspaces';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import { useCallback, useLayoutEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router';

// Path segments after the page that still make sense in another workspace.
const URL_SEGMENT_ALLOWLIST = new Set(['new', 'launch', 'focused-view']);

/**
 * Switch to another workspace, staying on the same page where possible, and record it as recent.
 * Shared by the workspace dropdown and the command palette. The returned function is stable.
 */
export const useSwitchWorkspace = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const { addRecentWorkspace } = useRecentWorkspaces();

  // Read at call time, so the callback never goes stale and never changes identity.
  const latest = useRef({ pathname: location.pathname, addRecentWorkspace });
  useLayoutEffect(() => {
    latest.current = { pathname: location.pathname, addRecentWorkspace };
  });

  return useCallback(
    (workspace: string) => {
      const { pathname, addRecentWorkspace: addRecent } = latest.current;
      // Segments are: '', 'workspaces', workspace name, page, then anything specific to that
      // workspace's resources, which is dropped unless allowlisted (e.g. a create page).
      const segments = pathname.split('/');
      if (segments[1] === 'workspaces' && segments[2]) {
        segments[2] = workspace;
        const segmentLength = URL_SEGMENT_ALLOWLIST.has(segments[4]) ? 5 : 4;
        navigate(segments.slice(0, segmentLength).join('/'));
      } else {
        navigate(getWorkspaceDetailsDefaultRoute(workspace));
      }
      addRecent(workspace);
    },
    [navigate]
  );
};
