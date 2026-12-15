// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { formatFileSize } from '@nemo/common/src/components/UploadModal/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { triggerDownload } from '@nemo/common/src/utils/file';
import { Stack, Text } from '@nvidia/foundations-react-core';
import { MediaPreviewState } from '@studio/components/FilesetFilePreviewPanel/MediaPreviewState';
import { useAudioPreviewSource } from '@studio/components/FilesetFilePreviewPanel/useAudioPreviewSource';
import { useFetchFileAsArrayBuffer } from '@studio/components/filesets/hooks/useDownloadFileAsArrayBuffer';
import { getFileNameFromPath } from '@studio/util/files';
import { useState } from 'react';

interface FilesetAudioPreviewProps {
  workspace: string;
  filesetName: string;
  filePath: string;
  fileUrl: string;
  mimeType: string | null;
  size?: number;
}

export function FilesetAudioPreview({
  workspace,
  filesetName,
  filePath,
  fileUrl,
  mimeType,
  size,
}: FilesetAudioPreviewProps) {
  const [failed, setFailed] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const toast = useToast();
  const fetchFile = useFetchFileAsArrayBuffer();
  const name = getFileNameFromPath(filePath);
  const playable =
    mimeType !== null && Boolean(document.createElement('audio').canPlayType(mimeType));
  const source = useAudioPreviewSource(
    fileUrl,
    playable && !failed ? (mimeType ?? undefined) : undefined
  );

  const download = async () => {
    setDownloading(true);
    try {
      const buffer = await fetchFile({ workspace, datasetName: filesetName, path: filePath });
      triggerDownload(buffer, name);
    } catch {
      toast.error('Unable to download the file. Please try again later.');
    } finally {
      setDownloading(false);
    }
  };

  if (!playable || failed || source === null) {
    return (
      <MediaPreviewState>
        <Stack align="center" gap="density-sm">
          <Text>Audio preview unavailable.</Text>
          <LoadingButton onClick={download} loading={downloading}>
            Download audio
          </LoadingButton>
        </Stack>
      </MediaPreviewState>
    );
  }
  if (!source) {
    return <MediaPreviewState loadingLabel="Loading audio…" />;
  }

  return (
    <MediaPreviewState>
      <Stack
        gap="density-sm"
        className="w-full max-w-lg min-w-0 rounded-lg border border-base bg-surface-raised p-density-lg"
      >
        <Text kind="body/semibold/md" className="break-all">
          {name}
        </Text>
        {size !== undefined && (
          <Text kind="body/regular/sm" className="text-fg-subdued">
            {formatFileSize(size)}
          </Text>
        )}
        <audio
          data-testid="fileset-audio-player"
          aria-label={name}
          className="w-full"
          src={source}
          controls
          preload="metadata"
          onError={() => setFailed(true)}
        />
      </Stack>
    </MediaPreviewState>
  );
}
