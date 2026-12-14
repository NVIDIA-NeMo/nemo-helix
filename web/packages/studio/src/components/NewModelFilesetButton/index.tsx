// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import type { ButtonProps } from '@nvidia/foundations-react-core';
import { CreateButton } from '@studio/components/common/CreateButton';
import { NewFilesetPanel } from '@studio/components/NewFilesetPanel';
import { useBoolean } from '@studio/util/hooks/useBoolean';
import type { FC } from 'react';

interface Props extends Omit<ButtonProps, 'onClick'> {
  expanded?: boolean;
  withIcon?: boolean;
  /** Control the panel from outside, e.g. so the command palette can open it. */
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}

export const NewModelFilesetButton: FC<Props> = ({ open, onOpenChange, ...buttonProps }) => {
  const [isOpenState, setOpenState, setClosedState] = useBoolean(false);
  const isOpen = open ?? isOpenState;
  // Local state too, so passing only onOpenChange still opens and closes the panel.
  const setOpen = () => {
    setOpenState();
    onOpenChange?.(true);
  };
  const setClosed = () => {
    setClosedState();
    onOpenChange?.(false);
  };

  return (
    <>
      <CreateButton onClick={() => setOpen()} {...buttonProps}>
        Create Model Fileset
      </CreateButton>
      <NewFilesetPanel open={isOpen} onClose={setClosed} purpose={FilesetPurpose.model} />
    </>
  );
};
