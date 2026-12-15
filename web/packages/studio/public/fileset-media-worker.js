// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

const previewPath = new globalThis.URL('fileset-media/', globalThis.registration.scope).pathname;

globalThis.addEventListener('install', (event) => event.waitUntil(globalThis.skipWaiting()));
globalThis.addEventListener('activate', (event) => event.waitUntil(globalThis.clients.claim()));

globalThis.addEventListener('message', (event) => {
  if (event.data === 'claim-fileset-media-client') {
    event.waitUntil(globalThis.clients.claim());
  }
});

globalThis.addEventListener('fetch', (event) => {
  const { request, clientId } = event;
  const url = new globalThis.URL(request.url);
  if (
    url.origin === globalThis.location.origin &&
    url.pathname.startsWith(previewPath) &&
    request.method === 'GET' &&
    request.destination === 'audio'
  ) {
    event.respondWith(streamAudio(request, clientId));
  }
});

async function streamAudio(request, clientId) {
  const client = await globalThis.clients.get(clientId);
  if (!client) {
    return new globalThis.Response(null, { status: 404 });
  }

  try {
    const { port1, port2 } = new globalThis.MessageChannel();
    const source = await new Promise((resolve, reject) => {
      const timeout = globalThis.setTimeout(() => {
        port1.close();
        reject(new Error('Audio preview request timed out'));
      }, 5000);
      port1.onmessage = ({ data }) => {
        globalThis.clearTimeout(timeout);
        port1.close();
        resolve(data);
      };
      client.postMessage({ audioPreviewUrl: request.url }, [port2]);
    });
    if (!source) {
      return new globalThis.Response(null, { status: 404 });
    }

    const headers = new globalThis.Headers(source.headers);
    const range = request.headers.get('Range');
    if (range) {
      headers.set('Range', range);
    }
    const upstream = await globalThis.fetch(source.url, {
      headers,
      credentials: source.credentials,
      signal: request.signal,
      redirect: 'error',
      cache: 'no-store',
    });
    if (!upstream.ok) {
      return new globalThis.Response(null, { status: upstream.status });
    }
    const responseHeaders = new globalThis.Headers(upstream.headers);
    responseHeaders.set('Content-Type', source.mimeType);
    responseHeaders.set('Cache-Control', 'no-store');
    return new globalThis.Response(upstream.body, {
      status: upstream.status,
      headers: responseHeaders,
    });
  } catch {
    return new globalThis.Response(null, { status: 502 });
  }
}
