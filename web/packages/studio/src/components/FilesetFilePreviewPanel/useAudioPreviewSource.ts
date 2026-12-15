// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { readBaseUrl } from '@nemo/runtime-config';
import { withHelixBrowserAuthRequest } from '@nemo/sdk/src/utils/platformRequest';
import { useEffect, useState } from 'react';

export function useAudioPreviewSource(fileUrl: string, mimeType: string | undefined) {
  const [source, setSource] = useState<string | null>();

  useEffect(() => {
    if (!mimeType) {
      return;
    }

    const serviceWorkers = navigator.serviceWorker;
    if (!serviceWorkers) {
      setSource(null);
      return;
    }

    const base = new URL(readBaseUrl(), window.location.origin);
    const scriptUrl = new URL('fileset-media-worker.js', base).href;
    const previewUrl = new URL(`fileset-media/${crypto.randomUUID()}`, base).href;
    const onMessage = async (event: MessageEvent) => {
      const port = event.ports[0];
      if (
        event.source !== serviceWorkers.controller ||
        event.data?.audioPreviewUrl !== previewUrl ||
        !port
      ) {
        return;
      }
      try {
        const { headers, credentials } = await withHelixBrowserAuthRequest();
        port.postMessage({
          url: fileUrl,
          mimeType,
          headers: Array.from(new Headers(headers)),
          credentials,
        });
      } catch {
        port.postMessage(null);
      } finally {
        port.close();
      }
    };

    const onControllerChange = () => {
      if (serviceWorkers.controller?.scriptURL === scriptUrl) {
        clearTimeout(timeout);
        setSource(previewUrl);
      }
    };
    const timeout = window.setTimeout(() => setSource(null), 8000);
    serviceWorkers.addEventListener('message', onMessage);
    serviceWorkers.addEventListener('controllerchange', onControllerChange);
    onControllerChange();
    let active = true;
    void serviceWorkers.register(scriptUrl).then(
      (registration) => {
        if (active && serviceWorkers.controller?.scriptURL !== scriptUrl) {
          registration.active?.postMessage('claim-fileset-media-client');
        }
      },
      () => {
        if (active && serviceWorkers.controller?.scriptURL !== scriptUrl) {
          clearTimeout(timeout);
          setSource(null);
        }
      }
    );

    return () => {
      active = false;
      clearTimeout(timeout);
      serviceWorkers.removeEventListener('message', onMessage);
      serviceWorkers.removeEventListener('controllerchange', onControllerChange);
    };
  }, [fileUrl, mimeType]);

  return source;
}
