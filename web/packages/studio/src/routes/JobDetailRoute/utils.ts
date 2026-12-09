// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { parseFilesetLocation } from '@nemo/common/src/components/DatasetFileSelect/parseFilesetLocation';
import type {
  HelixJobResultResponse,
  HelixJobStepWithContext,
} from '@nemo/sdk/generated/platform/schema';
import { FileStorageType } from '@nemo/sdk/generated/platform/schema/FileStorageType';

export interface ArtifactItem {
  resultName: string;
  workspace: string;
  fileset: string;
  objectPath: string;
}

export const resolveArtifactItems = (
  results: ReadonlyArray<HelixJobResultResponse>,
  workspaceFallback: string
): ArtifactItem[] => {
  const items: ArtifactItem[] = [];

  for (const result of results) {
    const url = result.artifact_url;
    if (!url) {
      continue;
    }
    if (result.artifact_storage_type !== FileStorageType.fileset) {
      continue;
    }
    if (!url.startsWith('fileset://') && url.includes(':')) {
      continue;
    }

    const parsed = parseFilesetLocation(url, workspaceFallback);
    if (!parsed?.objectPath) {
      continue;
    }

    items.push({
      resultName: result.name,
      workspace: parsed.workspace,
      fileset: parsed.name,
      objectPath: parsed.objectPath,
    });
  }

  return items;
};

interface BackendLink {
  label: string;
  url: string;
}

function isBackendLink(value: unknown): value is BackendLink {
  if (
    typeof value !== 'object' ||
    value === null ||
    !('label' in value) ||
    typeof value.label !== 'string' ||
    !value.label.trim() ||
    !('url' in value) ||
    typeof value.url !== 'string'
  ) {
    return false;
  }
  try {
    const url = new URL(value.url);
    return (
      (url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password
    );
  } catch {
    return false;
  }
}

export const resolveJobBackendLinks = (steps: ReadonlyArray<HelixJobStepWithContext>) =>
  steps.flatMap((step) => {
    const links: unknown = step.status_details?.links;
    if (!Array.isArray(links)) {
      return [];
    }
    const unique = new Map<string, BackendLink>();
    for (const link of links) {
      if (isBackendLink(link)) {
        const url = new URL(link.url).href;
        unique.set(JSON.stringify([link.label, url]), { label: link.label, url });
      }
    }
    return Array.from(unique.values(), (link) => ({
      ...link,
      stepId: step.id,
      stepName: step.name,
    }));
  });
