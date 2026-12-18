// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import {
  AnimatedChevron,
  Block,
  Button,
  Collapsible,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import type { DetailRow } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import type { FC, ReactNode } from 'react';

export interface DetailKVSectionProps {
  title: string;
  rows: DetailRow[];
  /** Rendered above the rows, for content that isn't a key-value pair. */
  slotStart?: ReactNode;
  /** Starts collapsed behind its title. */
  collapsible?: boolean;
}

/** A titled, unboxed section of key-value rows. Renders nothing when it has no content. */
export const DetailKVSection: FC<DetailKVSectionProps> = ({
  title,
  rows,
  slotStart,
  collapsible,
}) => {
  if (rows.length === 0 && !slotStart) {
    return null;
  }

  const content = (
    <Stack gap="density-md">
      {slotStart}
      {rows.length > 0 && (
        <Stack>
          {rows.map((row) => (
            <Block key={row.label} className="py-density-sm">
              <KVPair
                label={row.label}
                value={row.value}
                size="narrow"
                orientation="horizontal"
                attributes={{ value: { className: 'min-w-0 [overflow-wrap:anywhere]' } }}
              />
            </Block>
          ))}
        </Stack>
      )}
    </Stack>
  );

  return (
    <Stack role="region" aria-label={title} gap="density-md">
      {collapsible ? (
        <Collapsible
          slotTrigger={
            <Button asChild kind="tertiary" className="-ml-density-sm">
              <div>
                <Text kind="title/xs">{title}</Text>
                <AnimatedChevron />
              </div>
            </Button>
          }
        >
          {content}
        </Collapsible>
      ) : (
        <>
          <Text kind="title/xs">{title}</Text>
          {content}
        </>
      )}
    </Stack>
  );
};
