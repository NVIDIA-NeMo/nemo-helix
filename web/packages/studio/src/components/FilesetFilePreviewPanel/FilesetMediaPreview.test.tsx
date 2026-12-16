// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useFilesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { FilesetMediaPreview } from '@studio/components/FilesetFilePreviewPanel/FilesetMediaPreview';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { fireEvent, render, screen } from '@testing-library/react';

vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>();
  return { ...actual, useFilesDownloadFile: vi.fn() };
});

const props = {
  workspace: 'default',
  filesetName: 'videos',
  filePath: 'episodes/episode_00.mp4',
  enabled: true,
  size: 16 * 1024 * 1024,
  mimeType: 'video/mp4',
};
const createObjectURL = vi.fn();
const revokeObjectURL = vi.fn();

function downloadResult(data: Blob | undefined, error: Error | null = null, isLoading = false) {
  vi.mocked(useFilesDownloadFile).mockReturnValue({
    data,
    error,
    isLoading,
  } as ReturnType<typeof useFilesDownloadFile>);
}

describe('FilesetMediaPreview', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createObjectURL.mockReturnValue('blob:episode-00');
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL, revokeObjectURL }));
    downloadResult(new Blob(['video bytes'], { type: 'application/octet-stream' }));
  });

  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ['episodes/episode_00.mp4', 'video/mp4'],
    ['episodes/episode_00.WEBM', 'video/webm'],
    ['episodes/episode_00.m4v', 'video/mp4'],
    ['episodes/episode_00.ogv', 'video/ogg'],
    ['episodes/episode_00.mov', 'video/quicktime'],
  ])('renders %s with controls and keeps its URL valid for seeking', async (filePath, mimeType) => {
    const { unmount } = render(
      <TestProviders>
        <FilesetMediaPreview {...props} filePath={filePath} mimeType={mimeType} />
      </TestProviders>
    );
    const video = await screen.findByLabelText(filePath.split('/').at(-1)!);
    expect(video).toHaveAttribute('src', 'blob:episode-00');
    expect(video).toHaveAttribute('controls');
    expect(video).toHaveAttribute('playsinline');
    expect(video).not.toHaveAttribute('autoplay');
    expect(createObjectURL.mock.calls[0]![0].type).toBe(mimeType);
    Object.defineProperty(video, 'videoWidth', { value: 96 });
    fireEvent.loadedMetadata(video);
    expect(video).toBeInTheDocument();
    fireEvent.loadedData(video);
    fireEvent.seeking(video);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:episode-00');
  });

  it('renders audio with an audio element and offers a download on playback failure', async () => {
    render(
      <TestProviders>
        <FilesetMediaPreview {...props} filePath="clips/sample.wav" mimeType="audio/wav" />
      </TestProviders>
    );
    const audio = await screen.findByLabelText('sample.wav');
    expect(audio.tagName).toBe('AUDIO');
    expect(audio).toHaveAttribute('src', 'blob:episode-00');
    expect(createObjectURL.mock.calls[0]![0].type).toBe('audio/wav');
    fireEvent.error(audio);
    expect(screen.getByRole('link', { name: 'Download audio' })).toHaveAttribute(
      'download',
      'sample.wav'
    );
  });

  it('replaces the selected video, releases its URL and resets playback errors', async () => {
    const { rerender } = render(
      <TestProviders>
        <FilesetMediaPreview
          {...props}
          filePath="episodes/episode_00.mov"
          mimeType="video/quicktime"
        />
      </TestProviders>
    );
    fireEvent.error(await screen.findByLabelText('episode_00.mov'));
    expect(screen.getByText(/This video could not be played/)).toBeInTheDocument();
    const download = screen.getByRole('link', { name: 'Download video' });
    expect(download).toHaveAttribute('href', 'blob:episode-00');
    expect(download).toHaveAttribute('download', 'episode_00.mov');
    createObjectURL.mockReturnValue('blob:episode-01');
    downloadResult(new Blob(['next video']));
    rerender(
      <TestProviders>
        <FilesetMediaPreview {...props} filePath="episodes/episode_01.mp4" />
      </TestProviders>
    );
    expect(await screen.findByLabelText('episode_01.mp4')).toHaveAttribute(
      'src',
      'blob:episode-01'
    );
    expect(screen.queryByLabelText('episode_00.mov')).not.toBeInTheDocument();
    expect(screen.queryByText(/This video could not be played/)).not.toBeInTheDocument();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:episode-00');
  });

  it('offers the download when the browser only decodes audio', async () => {
    render(
      <TestProviders>
        <FilesetMediaPreview {...props} filePath="episodes/episode_00.ogv" mimeType="video/ogg" />
      </TestProviders>
    );
    const video = await screen.findByLabelText('episode_00.ogv');
    Object.defineProperty(video, 'videoWidth', { value: 0 });
    fireEvent.loadedMetadata(video);
    expect(video).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Download video' })).toHaveAttribute(
      'download',
      'episode_00.ogv'
    );
  });

  it('releases the URL when fetching is disabled', async () => {
    const { rerender } = render(
      <TestProviders>
        <FilesetMediaPreview {...props} />
      </TestProviders>
    );
    await screen.findByLabelText('episode_00.mp4');
    rerender(
      <TestProviders>
        <FilesetMediaPreview {...props} enabled={false} />
      </TestProviders>
    );
    expect(screen.queryByLabelText('episode_00.mp4')).not.toBeInTheDocument();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:episode-00');
  });

  it.each([16 * 1024 * 1024 + 1, undefined])(
    'waits for a click when the size is %s and resets on selection',
    async (size) => {
      const preview = (filePath: string) => (
        <TestProviders>
          <FilesetMediaPreview {...props} filePath={filePath} size={size} />
        </TestProviders>
      );
      const { rerender } = render(preview('a.mp4'));
      expect(useFilesDownloadFile).not.toHaveBeenCalled();
      if (size !== undefined) {
        expect(screen.getByText(/entire file \(16 MB\)/)).toBeInTheDocument();
      }
      fireEvent.click(screen.getByRole('button', { name: 'Load video preview' }));
      expect(await screen.findByLabelText('a.mp4')).toBeInTheDocument();
      vi.mocked(useFilesDownloadFile).mockClear();
      rerender(preview('b.mp4'));
      expect(screen.getByRole('button', { name: 'Load video preview' })).toBeInTheDocument();
      expect(useFilesDownloadFile).not.toHaveBeenCalled();
    }
  );

  it('shows download progress', () => {
    downloadResult(undefined, null, true);
    render(
      <TestProviders>
        <FilesetMediaPreview {...props} />
      </TestProviders>
    );
    expect(screen.getByLabelText('Loading video...')).toBeInTheDocument();
    expect(createObjectURL).not.toHaveBeenCalled();
  });

  it('shows download failures without creating a media URL', () => {
    downloadResult(undefined, new Error('Access denied'));
    render(
      <TestProviders>
        <FilesetMediaPreview {...props} />
      </TestProviders>
    );
    expect(screen.getByText('Error: Access denied')).toBeInTheDocument();
    expect(createObjectURL).not.toHaveBeenCalled();
  });
});
