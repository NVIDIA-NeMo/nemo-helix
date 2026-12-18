// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Text } from '@nvidia/foundations-react-core';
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

export function HelixVersion() {
  const { data: clusterInfo } = useClusterInfo();
  const label = clusterInfo ? versionLabel(clusterInfo) : undefined;
  if (!label) {
    return null;
  }
  return (
    <Text kind="body/regular/xs" className="block px-4 py-2 text-secondary">
      {label}
    </Text>
  );
}
