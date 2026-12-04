// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';
import { logger } from '@nemo/common/src/utils/logger';
import { Refresh } from '@nemo/icons/icons';
import { Button, Notification } from '@nvidia/foundations-react-core';
import { BUILD_ID, STUDIO_VERSION_URL } from '@studio/constants/environment';
import { createVersionPoller, fetchStudioVersion } from '@studio/util/versionPoller';
import { useEffect, useState } from 'react';

interface NewVersionNotifierProps {
  /** The build this tab loaded; defaults to the page's. Without one the check is off. */
  currentBuild?: string;
}

/**
 * Watches for a Studio upgrade while the tab stays open and, once the server serves a different
 * build, shows a notification in the bottom right offering a reload. It stays until dismissed and
 * appears once per tab.
 */
export const NewVersionNotifier = ({ currentBuild = BUILD_ID }: NewVersionNotifierProps) => {
  const [isOpen, setIsOpen] = useState(false);

  useEffect(() => {
    if (!currentBuild) {
      return;
    }
    const poller = createVersionPoller({
      currentBuild,
      fetchVersion: () => fetchStudioVersion(STUDIO_VERSION_URL),
      onNewVersion: (version) => {
        logger.info(
          `New Studio build ${version.build} (revision ${version.revision || 'unknown'}) is available`
        );
        setIsOpen(true);
      },
    });
    poller.start();
    return poller.stop;
  }, [currentBuild]);

  return (
    // Always rendered, so screen readers announce the notification when it is added.
    <div role="status" className="fixed right-4 bottom-4 z-1100 w-[calc(100vw-2rem)] max-w-md">
      {isOpen && (
        <Notification
          status="warning"
          slotSubheading="Reload to get the latest build. Unsaved changes on this page will be lost."
          slotFooter={
            <Button kind="secondary" size="small" onClick={() => browserPage.reload()}>
              <Refresh size="16" aria-hidden />
              Reload
            </Button>
          }
          onClose={() => setIsOpen(false)}
          className="transition duration-300 ease-out motion-reduce:transition-none starting:translate-y-4 starting:opacity-0"
        >
          A new version of Studio is available.
        </Notification>
      )}
    </div>
  );
};
