// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type Attachment as ComposerAttachment,
  ComposerPrimitive,
  useAttachmentRuntime,
} from '@assistant-ui/react';
import { IconImage } from '@nemo/icons/icons';
import { Attachment, type AttachmentProps, Tooltip } from '@nvidia/foundations-react-core';
import { useEffect, useState } from 'react';
const useImagePreviewUrl = (file?: File): string | undefined => {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    if (!file) {
      setUrl(undefined);
      return undefined;
    }
    const objectUrl = URL.createObjectURL(file);
    setUrl(objectUrl);
    return () => {
      URL.revokeObjectURL(objectUrl);
      setUrl(undefined);
    };
  }, [file]);
  return url;
};

const ATTACHMENT_STATUS: Partial<
  Record<ComposerAttachment['status']['type'], AttachmentProps['status']>
> = {
  running: 'uploading',
  incomplete: 'error',
};

const ComposerAttachmentChip = ({ attachment }: { attachment: ComposerAttachment }) => {
  const attachmentRuntime = useAttachmentRuntime();
  const liftedImage = attachment.content?.find((part) => part.type === 'image')?.image;
  const previewFromFile = useImagePreviewUrl(attachment.file);
  const previewUrl = previewFromFile ?? liftedImage;
  const status = ATTACHMENT_STATUS[attachment.status.type];
  return (
    <li>
        <Tooltip slotContent={attachment.name}>
          <Attachment
            kind="media"
            status={status}
            slotMedia={
              previewUrl ? (
                <img src={previewUrl} alt="" draggable={false} />
              ) : (
                <IconImage size="18" />
              )
            }
            slotDescription={status === 'error' ? 'Could not attach the image' : undefined}
            onRemove={() => void attachmentRuntime.remove()}
          >
            {attachment.name}
          </Attachment>
        </Tooltip>
    </li>
  );
};

/**
 * Renders the current composer's attachments as a wrapping list of KUI media
 * `Attachment` tiles. Collapses to nothing (`empty:hidden`) when there are no attachments.
 * Reads from the surrounding `ComposerPrimitive.Root`, so it works for both the
 * main prompt composer and the inline edit composer.
 */
export const ComposerAttachmentsRow = () => (
  <ul
    role="list"
    aria-label="Attachments"
    className="flex flex-wrap gap-density-xs p-density-xs empty:hidden"
    data-testid="assistant-chat-composer-attachments"
  >
    <ComposerPrimitive.Attachments>
      {({ attachment }) => <ComposerAttachmentChip attachment={attachment} />}
    </ComposerPrimitive.Attachments>
  </ul>
);
