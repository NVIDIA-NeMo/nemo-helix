/*
 * SPDX-FileCopyrightText: Copyright (c) 2024 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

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

export const NewDatasetButton: FC<Props> = ({ open, onOpenChange, ...buttonProps }) => {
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
        Create Dataset
      </CreateButton>
      <NewFilesetPanel open={isOpen} onClose={setClosed} />
    </>
  );
};
