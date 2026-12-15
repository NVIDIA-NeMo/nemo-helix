// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useDatasetFileContent } from '@studio/api/datasets/useDatasetFileContent';
import { FilesetFilePreviewContent } from '@studio/components/FilesetFilePreviewPanel/FilesetFilePreviewContent';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { fireEvent, render, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/providers/workers/useWorkers', () => ({
  useWorkers: () => ({ createWorker: vi.fn() }),
}));

vi.mock('@studio/components/FilesetFilePreviewPanel/FilesetImagePreview', () => ({
  FilesetImagePreview: ({ filePath }: { filePath: string }) => <img alt={filePath} />,
}));

vi.mock('@studio/api/datasets/useDatasetFileContent', async (importOriginal) => {
  const actual =
    await importOriginal<typeof import('@studio/api/datasets/useDatasetFileContent')>();
  return { ...actual, useDatasetFileContent: vi.fn(actual.useDatasetFileContent) };
});

vi.mock('@studio/components/FilesetFilePreviewPanel/FilesetVideoPreview', () => ({
  FilesetVideoPreview: ({ filePath }: { filePath: string }) => <video aria-label={filePath} />,
}));

vi.mock('@studio/components/FilesetFilePreviewPanel/useAudioPreviewSource', () => ({
  useAudioPreviewSource: (_fileUrl: string, mimeType: string | undefined) =>
    mimeType ? '/fileset-media/test-audio' : undefined,
}));

const baseProps = {
  workspace: 'default',
  filesetName: 'test-dataset',
  filePath: 'folder/data.json',
};

describe('FilesetFilePreviewContent', () => {
  it('renders breadcrumbs + editor in the inline (default) mode', async () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          fileContent='{"key": "value"}'
          isLoading={false}
          file={{ type: 'file', path: 'folder/data.json', size: 100, oid: 'oid-1' }}
        />
      </TestProviders>
    );
    // Breadcrumbs render with fileset name, folder, and file segments.
    expect(screen.getByText('test-dataset')).toBeInTheDocument();
    expect(screen.getByText('folder')).toBeInTheDocument();
    expect(screen.getByText('data.json')).toBeInTheDocument();
    // Editor present.
    expect(await screen.findByTestId('nv-code-editor-root')).toBeInTheDocument();
  });

  it('hides the inline header when hideHeader is true (for SidePanel-wrapper hosts)', () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          fileContent="content"
          isLoading={false}
          hideHeader
        />
      </TestProviders>
    );
    // Header content does NOT render: no fileset name, no folder, no filename anywhere.
    expect(screen.queryByText('test-dataset')).toBeNull();
    expect(screen.queryByText('folder')).toBeNull();
    expect(screen.queryByText('data.json')).toBeNull();
  });

  it('keeps the breadcrumbs but drops the file actions menu when hideFileActions is true', () => {
    const file = { type: 'file' as const, path: 'folder/data.json', size: 100, oid: 'oid-1' };
    const { rerender } = render(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          fileContent="content"
          isLoading={false}
          file={file}
        />
      </TestProviders>
    );
    expect(screen.getByRole('button', { name: 'Open file actions menu' })).toBeInTheDocument();

    rerender(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          fileContent="content"
          isLoading={false}
          file={file}
          hideFileActions
        />
      </TestProviders>
    );
    expect(screen.getByText('data.json')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open file actions menu' })).toBeNull();
  });

  it('shows the loading state', () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent {...baseProps} isLoading />
      </TestProviders>
    );
    // Loading + error UI now lives inside FileContentPreview (the spinner has aria-label="Loading...").
    expect(screen.getByLabelText('Loading...')).toBeInTheDocument();
  });

  it('shows the error state', () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent {...baseProps} isLoading={false} error={new Error('boom')} />
      </TestProviders>
    );
    expect(screen.getByText('Error: boom')).toBeInTheDocument();
  });

  it('uses the image preview instead of the text editor for image files', async () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent {...baseProps} filePath="folder/chart.png" />
      </TestProviders>
    );

    expect(await screen.findByRole('img', { name: 'folder/chart.png' })).toBeInTheDocument();
    expect(screen.queryByTestId('nv-code-editor-root')).not.toBeInTheDocument();
  });

  it.each([
    'folder/episode.mp4',
    'folder/episode.MP4',
    'folder/episode.webm',
    'folder/episode.m4v',
    'folder/episode.ogv',
    'folder/episode.mov',
  ])('uses a video player without requesting text for %s', async (filePath) => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent {...baseProps} filePath={filePath} />
      </TestProviders>
    );
    expect(await screen.findByLabelText(filePath)).toBeInTheDocument();
    expect(screen.queryByTestId('nv-code-editor-root')).not.toBeInTheDocument();
    expect(useDatasetFileContent).toHaveBeenLastCalledWith(
      expect.objectContaining({ path: filePath, enabled: false })
    );
  });

  it.each([
    ['folder/sample.WAV', 'application/octet-stream'],
    ['folder/sample', 'audio/wav'],
  ])(
    'streams audio for %s and offers a download on playback failure',
    async (filePath, mimeType) => {
      const canPlayType = vi
        .spyOn(HTMLMediaElement.prototype, 'canPlayType')
        .mockReturnValue('probably');
      try {
        server.use(
          http.head(
            '*/apis/files/v2/workspaces/default/filesets/test-dataset/-/*',
            () =>
              new HttpResponse(null, {
                headers: { 'Content-Type': mimeType, 'Content-Length': '2048' },
              })
          )
        );
        render(
          <TestProviders>
            <FilesetFilePreviewContent {...baseProps} filePath={filePath} hideHeader />
          </TestProviders>
        );

        const player = await screen.findByTestId('fileset-audio-player');
        expect(player).toHaveAttribute('controls');
        expect(player).toHaveAttribute('preload', 'metadata');
        expect(player).toHaveAttribute('src', '/fileset-media/test-audio');
        expect(screen.getByText(filePath.split('/').at(-1)!)).toBeInTheDocument();
        expect(screen.getByText(/2\s*KB/i)).toBeInTheDocument();
        expect(useDatasetFileContent).toHaveBeenLastCalledWith(
          expect.objectContaining({ path: filePath, enabled: false })
        );

        fireEvent.error(player);
        expect(screen.getByRole('button', { name: 'Download audio' })).toBeInTheDocument();
        expect(player).not.toBeInTheDocument();
      } finally {
        canPlayType.mockRestore();
      }
    }
  );

  it('offers a download when the browser cannot play the audio type', async () => {
    const canPlayType = vi.spyOn(HTMLMediaElement.prototype, 'canPlayType').mockReturnValue('');
    try {
      render(
        <TestProviders>
          <FilesetFilePreviewContent {...baseProps} filePath="sample.opus" />
        </TestProviders>
      );
      expect(await screen.findByRole('button', { name: 'Download audio' })).toBeInTheDocument();
      expect(screen.queryByTestId('fileset-audio-player')).not.toBeInTheDocument();
      expect(canPlayType).toHaveBeenCalledWith('audio/ogg; codecs=opus');
    } finally {
      canPlayType.mockRestore();
    }
  });

  it('keeps unsupported videos out of the text editor', async () => {
    render(
      <TestProviders>
        <FilesetFilePreviewContent {...baseProps} filePath="episode.avi" />
      </TestProviders>
    );
    expect(
      await screen.findByText('Text preview not available for binary files.')
    ).toBeInTheDocument();
    expect(screen.queryByTestId('nv-code-editor-root')).not.toBeInTheDocument();
  });

  it('invokes onFolderClick with the cumulative folder path', () => {
    const onFolderClick = vi.fn();
    render(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          filePath="folder1/folder2/file.txt"
          fileContent=""
          isLoading={false}
          onFolderClick={onFolderClick}
        />
      </TestProviders>
    );
    fireEvent.click(screen.getByText('folder2'));
    expect(onFolderClick).toHaveBeenCalledWith('folder1/folder2');
  });

  it('invokes onFilesetClick on fileset breadcrumb click', () => {
    const onFilesetClick = vi.fn();
    render(
      <TestProviders>
        <FilesetFilePreviewContent
          {...baseProps}
          fileContent=""
          isLoading={false}
          onFilesetClick={onFilesetClick}
        />
      </TestProviders>
    );
    fireEvent.click(screen.getByText('test-dataset'));
    expect(onFilesetClick).toHaveBeenCalledTimes(1);
  });
});
