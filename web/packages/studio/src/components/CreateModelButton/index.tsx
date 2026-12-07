// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ButtonProps } from '@nvidia/foundations-react-core';
import { CreateButton } from '@studio/components/common/CreateButton';
import { CreateModelModal } from '@studio/components/CreateModelModal';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBoolean } from '@studio/util/hooks/useBoolean';
import type { FC } from 'react';

type CreateModelButtonProps = Omit<ButtonProps, 'onClick' | 'color'>;

export const CreateModelButton: FC<CreateModelButtonProps> = (buttonProps) => {
  const [isOpen, open, close] = useBoolean(false);
  const workspace = useWorkspaceFromPath();

  return (
    <>
      <CreateButton onClick={open} {...buttonProps}>
        Create Model
      </CreateButton>
      {isOpen && <CreateModelModal open={isOpen} onClose={close} workspace={workspace} />}
    </>
  );
};
