// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createFilePreviewDownload } from '@nemo/common/src/components/FilesetPicker/createFilePreviewDownload';
import { FILE_PREVIEW_MAX_BYTES } from '@nemo/common/src/utils/fileContent';

const FILE_URL = 'https://platform.test/apis/files/v2/workspaces/default/filesets/chat/-/';

const headResponse = (size: number) =>
  new Response(null, { headers: { 'content-length': String(size) } });

const download = (token = 'tok') =>
  createFilePreviewDownload({
    apiBaseUrl: 'https://platform.test',
    auth: { getAccessToken: () => token },
  });

const requestOf = (call: number) => {
  const [url, init] = vi.mocked(fetch).mock.calls[call];
  return { url, method: init?.method ?? 'GET', headers: new Headers(init?.headers) };
};

describe('createFilePreviewDownload', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('downloads a file that fits the preview whole, with the bearer token', async () => {
    vi.mocked(fetch)
      .mockResolvedValueOnce(headResponse(FILE_PREVIEW_MAX_BYTES))
      .mockResolvedValueOnce(new Response('rows'));

    const blob = await download()('default', 'chat', 'train.jsonl');

    expect(await blob.text()).toBe('rows');
    expect(requestOf(0)).toMatchObject({ url: `${FILE_URL}train.jsonl`, method: 'HEAD' });
    expect(requestOf(1).headers.get('Authorization')).toBe('Bearer tok');
    expect(requestOf(1).headers.has('Range')).toBe(false);
  });

  it('requests one byte past the preview for a larger file', async () => {
    vi.mocked(fetch)
      .mockResolvedValueOnce(headResponse(FILE_PREVIEW_MAX_BYTES + 1))
      .mockResolvedValueOnce(new Response('partial'));

    await download()('default', 'chat', 'train/part 1.jsonl');

    expect(requestOf(1).url).toBe(`${FILE_URL}train%2Fpart%201.jsonl`);
    expect(requestOf(1).headers.get('Range')).toBe(`bytes=0-${FILE_PREVIEW_MAX_BYTES}`);
  });

  it('downloads parquet whole without a HEAD', async () => {
    vi.mocked(fetch).mockResolvedValueOnce(new Response('PAR1'));

    await download()('default', 'chat', 'train.parquet');

    expect(fetch).toHaveBeenCalledTimes(1);
    expect(requestOf(0).headers.has('Range')).toBe(false);
  });

  it('sends no Authorization header without a token', async () => {
    vi.mocked(fetch)
      .mockResolvedValueOnce(headResponse(4))
      .mockResolvedValueOnce(new Response('rows'));

    await download('')('default', 'chat', 'train.jsonl');

    expect(requestOf(1).headers.has('Authorization')).toBe(false);
  });

  it('reports a failed request', async () => {
    vi.mocked(fetch).mockResolvedValueOnce(new Response(null, { status: 403 }));

    await expect(download()('default', 'chat', 'train.jsonl')).rejects.toThrow(
      "Couldn't load the file (HTTP 403)."
    );
  });
});
