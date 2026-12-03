// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { Anchor, Block, Stack, Text } from '@nvidia/foundations-react-core';
import type { DetailRow } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import { useState, type FC, type ReactNode } from 'react';

export interface DetailKVSectionProps {
  title: string;
  rows: DetailRow[];
  /** Rendered above the rows, for content that isn't a key-value pair. */
  slotStart?: ReactNode;
  /** Rendered under the rows. */
  children?: ReactNode;
  /** Starts collapsed, with an "Expand section" link under the title to open it. */
  collapsible?: boolean;
}

/** A titled, unboxed section of key-value rows. Empty sections vanish. */
export const DetailKVSection: FC<DetailKVSectionProps> = ({
  title,
  rows,
  slotStart,
  children,
  collapsible,
}) => {
  const [isOpen, setIsOpen] = useState(!collapsible);
  if (rows.length === 0 && !slotStart && !children) return null;

  const toggle = (label: string) => (
    <Anchor asChild textKind="body/regular/sm">
      <button type="button" aria-expanded={isOpen} onClick={() => setIsOpen((open) => !open)}>
        {label}
      </button>
    </Anchor>
  );

  return (
    <Stack role="region" aria-label={title} gap="density-md">
      <Text kind="title/xs">{title}</Text>
      {collapsible && !isOpen && toggle('Expand section')}
      {isOpen && (
        <>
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
                    attributes={{ value: { className: 'min-w-0' } }}
                  />
                </Block>
              ))}
            </Stack>
          )}
          {children}
          {collapsible && toggle('Collapse section')}
        </>
      )}
    </Stack>
  );
};
