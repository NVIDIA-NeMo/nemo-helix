// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { formatFileSize } from '@nemo/common/src/components/UploadModal/utils';
import type { AgentImage } from '@nemo/sdk/generated/agents/schema/AgentImage';
import type { AgentImageProtectedByItem } from '@nemo/sdk/generated/agents/schema/AgentImageProtectedByItem';
import { Badge, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { shortRevision } from '@studio/routes/agents/AgentDetailRoute/helpers';
import { formatDateTime } from '@studio/util/date';
import type { FC } from 'react';

interface ImageRowProps {
  image: AgentImage;
  isFirst: boolean;
}

const reasonLabel = (reason: AgentImageProtectedByItem, image: AgentImage): string => {
  if (reason === 'referenced') {
    return image.deployments.length ? `Used by ${image.deployments.join(', ')}` : 'In use';
  }
  if (reason === 'current') return 'Newest build';
  return image.eligible_for_cleanup_at
    ? `Recent, kept until ${formatDateTime(image.eligible_for_cleanup_at)}`
    : 'Recent';
};

/** One image the platform built for the agent, with why the image sweep keeps it. */
export const ImageRow: FC<ImageRowProps> = ({ image, isFirst }) => (
  <Flex align="start" gap="2" className={`px-4 py-3 ${isFirst ? '' : 'border-t border-base'}`}>
    <Stack gap="0" className="min-w-0 flex-1">
      {(image.tags.length ? image.tags : [image.id]).map((tag) => (
        <Text key={tag} kind="body/semibold/sm" className="truncate font-mono" title={tag}>
          {tag}
        </Text>
      ))}
      <Text kind="body/regular/xs" className="text-secondary">
        {[
          `Built ${formatDateTime(image.created)}`,
          formatFileSize(image.size_bytes),
          image.spec_revision ? `revision ${shortRevision(image.spec_revision)}` : null,
        ]
          .filter(Boolean)
          .join(' · ')}
      </Text>
    </Stack>
    <Flex gap="1" wrap="wrap" justify="end">
      {image.protected_by.length ? (
        image.protected_by.map((reason) => (
          <Badge key={reason} kind="solid" color={reason === 'young' ? 'gray' : 'green'}>
            {reasonLabel(reason, image)}
          </Badge>
        ))
      ) : (
        <Badge kind="solid" color="yellow">
          Removed at next cleanup
        </Badge>
      )}
    </Flex>
  </Flex>
);
