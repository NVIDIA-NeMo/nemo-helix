// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useClusterInfo, type ClusterInfo } from '@studio/api/clusterInfo';

const SHORT_COMMIT_LENGTH = 7;

const versionLabel = ({ releaseVersion, revision }: ClusterInfo): string | undefined => {
  if (releaseVersion) {
    return `NeMo Helix ${releaseVersion}`;
  }
  if (revision) {
    return `NeMo Helix @ ${revision.slice(0, SHORT_COMMIT_LENGTH)}`;
  }
  return undefined;
};

export const useHelixVersionLabel = (): string | undefined => {
  const { data: clusterInfo } = useClusterInfo();
  if (!clusterInfo) {
    return undefined;
  }
  return versionLabel(clusterInfo);
};
