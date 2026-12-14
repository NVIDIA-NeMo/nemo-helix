// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SshHostKey } from '@nemo/sdk/generated/platform/schema';
import { SSH_HOST_KEYS_QUERY_KEY, useSshHostKeys } from '@studio/api/files/useSshHostKeys';
import { sshHostOf } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import { type UseQueryResult, useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export interface SshHostTrust {
  hostKeys: UseQueryResult<SshHostKey[], Error>;
  settled: boolean;
  host: string | undefined;
  trusted: boolean;
  setTrusted: (trusted: boolean) => void;
  knownHosts: string;
  reset: () => void;
}

/** ssh's first-connection prompt as state: only the key shown, for the host in the URL now, is trusted. */
export const useSshHostTrust = (workspace: string, url: string | undefined): SshHostTrust => {
  const { scan: hostKeys, settled } = useSshHostKeys(workspace, url);
  const [trustedLine, setTrustedLine] = useState<string | null>(null);
  const shownLine = settled ? hostKeys.data?.[0]?.known_hosts_line : undefined;
  // Trust is bound to the exact key shown, so a new host or a changed key asks again.
  const trusted = Boolean(shownLine) && trustedLine === shownLine;
  const setTrusted = useCallback(
    (next: boolean) => setTrustedLine(next ? (shownLine ?? null) : null),
    [shownLine]
  );
  const queryClient = useQueryClient();
  const reset = useCallback(() => {
    setTrustedLine(null);
    queryClient.removeQueries({ queryKey: [SSH_HOST_KEYS_QUERY_KEY] });
  }, [queryClient]);
  return {
    hostKeys,
    settled,
    host: url ? sshHostOf(url) : undefined,
    trusted,
    setTrusted,
    knownHosts: trusted ? (shownLine ?? '') : '',
    reset,
  };
};
