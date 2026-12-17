// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useAgentsListAgentImages } from '@nemo/sdk/generated/agents/agents';
import { Block, Stack, Text } from '@nvidia/foundations-react-core';
import { DetailPanel } from '@studio/components/DetailPanel';
import { ImageRow } from '@studio/routes/agents/AgentDetailRoute/components/ImageRow';
import type { FC } from 'react';

interface ImagesTabProps {
  workspace: string;
  agentName?: string;
}

/**
 * Images the platform built for the agent. They are removed only by the cleanup sweep, which
 * keeps an image while a deployment uses it, while it is the newest build, or while it is recent.
 */
export const ImagesTab: FC<ImagesTabProps> = ({ workspace, agentName }) => {
  const {
    data: images = [],
    isPending,
    isError,
  } = useAgentsListAgentImages(workspace, agentName ?? '', { query: { enabled: !!agentName } });

  const emptyMessage = () => {
    if (isError) return 'Could not load images.';
    if (isPending) return 'Loading images…';
    return 'No images built on this platform. Package the agent from the Deployment tab.';
  };

  return (
    <Stack gap="5" className="w-full">
      <DetailPanel title="Images" flush>
        {images.length ? (
          <Stack gap="0">
            {images.map((image, index) => (
              <ImageRow key={image.id} image={image} isFirst={index === 0} />
            ))}
          </Stack>
        ) : (
          <Block className="p-4">
            <Text kind="body/regular/sm" className="text-secondary">
              {emptyMessage()}
            </Text>
          </Block>
        )}
      </DetailPanel>
    </Stack>
  );
};
