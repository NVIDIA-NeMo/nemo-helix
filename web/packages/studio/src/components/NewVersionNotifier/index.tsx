// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { logger } from '@nemo/common/src/utils/logger';
import { NewVersionToast } from '@studio/components/NewVersionNotifier/NewVersionToast';
import { BUILD_ID, STUDIO_VERSION_URL } from '@studio/constants/environment';
import { createVersionPoller, fetchStudioVersion } from '@studio/util/versionPoller';
import { useEffect } from 'react';

interface NewVersionNotifierProps {
  /** The build this tab loaded; defaults to the page's. Without one the check is off. */
  currentBuild?: string;
}

/**
 * Watches for a Studio upgrade while the tab stays open and, once the server serves a different
 * build, shows a toast offering a reload. The toast stays until dismissed and appears once per tab.
 */
export const NewVersionNotifier = ({ currentBuild = BUILD_ID }: NewVersionNotifierProps) => {
  const toast = useToast();

  useEffect(() => {
    if (!currentBuild) return;
    const poller = createVersionPoller({
      currentBuild,
      fetchVersion: () => fetchStudioVersion(STUDIO_VERSION_URL),
      onNewVersion: (version) => {
        logger.info(
          `New Studio build ${version.build} (revision ${version.revision || 'unknown'}) is available`
        );
        toast.info(<NewVersionToast />, { durationMs: false });
      },
    });
    poller.start();
    return poller.stop;
  }, [currentBuild, toast]);

  return null;
};
