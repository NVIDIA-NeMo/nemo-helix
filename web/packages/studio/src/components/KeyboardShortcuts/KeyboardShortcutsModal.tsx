// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Kbd, Modal, ModalCloseButton, Stack, Text } from '@nvidia/foundations-react-core';
import { GO_TO_SHORTCUTS } from '@studio/components/KeyboardShortcuts/shortcuts';
import { getShortcutKeyLabels } from '@studio/util/keyboard';
import type { FC, ReactNode } from 'react';

export interface KeyboardShortcutsModalProps {
  open: boolean;
  onClose: () => void;
  /** The go-to shortcuts this workspace can use, from `resolveGoToTargets`. */
  goToTargets: ReadonlyMap<string, string>;
}

interface ShortcutRow {
  readonly description: string;
  readonly keys: ReactNode;
}

/** The `?` dialog: every shortcut that works in this workspace, by section. */
export const KeyboardShortcutsModal: FC<KeyboardShortcutsModalProps> = ({
  open,
  onClose,
  goToTargets,
}) => {
  const keys = getShortcutKeyLabels();
  const sections: { heading: string; rows: ShortcutRow[] }[] = [
    {
      heading: 'General',
      rows: [
        {
          description: 'Open command palette',
          keys: <Kbd items={[keys.accelerator, 'K']} size="small" />,
        },
        { description: 'Focus search on this page', keys: <Kbd size="small">/</Kbd> },
        { description: 'Show keyboard shortcuts', keys: <Kbd size="small">?</Kbd> },
      ],
    },
    {
      heading: 'Go To',
      rows: GO_TO_SHORTCUTS.filter(({ key }) => goToTargets.has(key)).map(({ key, label }) => ({
        description: label,
        keys: <Kbd items={['G', key.toUpperCase()]} slotSeparator="then" size="small" />,
      })),
    },
    {
      heading: 'In the Command Palette',
      rows: [
        {
          description: 'Move between results',
          keys: <Kbd items={[keys.arrowUp, keys.arrowDown]} size="small" />,
        },
        { description: 'Open the highlighted result', keys: <Kbd size="small">{keys.enter}</Kbd> },
        { description: 'Close', keys: <Kbd size="small">{keys.escape}</Kbd> },
      ],
    },
  ];

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      portal
      hideCloseButton
      slotHeading="Keyboard Shortcuts"
      slotFooter={<ModalCloseButton kind="tertiary">Close</ModalCloseButton>}
    >
      <Stack gap="density-lg">
        <Text kind="body/regular/sm" className="text-secondary">
          Single-key shortcuts are off while you type in a field.
        </Text>
        {sections
          .filter(({ rows }) => rows.length > 0)
          .map(({ heading, rows }) => (
            <section key={heading} aria-label={heading}>
              <Text kind="label/bold/sm" className="text-secondary">
                {heading}
              </Text>
              <dl>
                {rows.map(({ description, keys: rowKeys }) => (
                  <div
                    key={description}
                    className="flex items-center justify-between gap-density-lg border-b border-base py-density-sm"
                  >
                    <dt>
                      <Text kind="body/regular/sm">{description}</Text>
                    </dt>
                    <dd>{rowKeys}</dd>
                  </div>
                ))}
              </dl>
            </section>
          ))}
      </Stack>
    </Modal>
  );
};
