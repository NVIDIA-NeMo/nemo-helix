// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExternalLink } from '@nemo/common/src/components/ExternalLink';
import type { AgentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { shortRevision } from '@studio/routes/agents/AgentDetailRoute/helpers';
import type { FC } from 'react';

interface CommitLinkProps {
  source?: AgentSpecSource;
  revision: string;
}

export const CommitLink: FC<CommitLinkProps> = ({ source, revision }) =>
  source?.commitUrl ? (
    <ExternalLink href={source.commitUrl(revision)} textKind="body/regular/sm">
      {shortRevision(revision)}
    </ExternalLink>
  ) : (
    <>{shortRevision(revision)}</>
  );
