// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ButtonProps } from '@nvidia/foundations-react-core';
import { CreateButton } from '@studio/components/common/CreateButton';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getWorkspaceNewModelRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate, useSearchParams } from 'react-router';

type CreateModelButtonProps = Omit<ButtonProps, 'onClick' | 'color'>;

export const CreateModelButton: FC<CreateModelButtonProps> = (buttonProps) => {
  const navigate = useNavigate();
  const [catalogSearchParams] = useSearchParams();
  const workspace = useWorkspaceFromPath();

  return (
    <CreateButton
      onClick={() => navigate(getWorkspaceNewModelRoute(workspace, catalogSearchParams))}
      {...buttonProps}
    >
      Create Model
    </CreateButton>
  );
};
