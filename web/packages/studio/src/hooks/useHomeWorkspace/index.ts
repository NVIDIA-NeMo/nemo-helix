// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { useSelectedWorkspace } from '@studio/providers/workspace';

export const useHomeWorkspace = (): string => {
  const pathWorkspace = useWorkspaceFromPathIfExists();
  const { selectedWorkspace } = useSelectedWorkspace();
  return pathWorkspace ?? selectedWorkspace ?? DEFAULT_WORKSPACE;
};
