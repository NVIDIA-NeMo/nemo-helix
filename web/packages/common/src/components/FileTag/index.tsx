// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Attachment,
  type AttachmentProps,
  Button,
  Flex,
} from '@nvidia/foundations-react-core';
import type { FC, MouseEventHandler, ReactNode } from 'react';

export type FileTagStatus = 'success' | 'pending' | 'error' | 'idle';

export interface FileTagProps {
  fileName?: string;
  /**
   * The file's state. `success` and `error` show as the matching Attachment status.
   * `pending` (selected but not uploaded yet) and `idle` show no status.
   */
  status?: FileTagStatus;
  /** The detail line under the file name, such as its size or what went wrong. */
  description?: ReactNode;
  noFileText?: string;
  required?: boolean;
  onNoFileClick?: () => void;
  /** The preview before the file name. Defaults to a document icon that follows `status`. */
  slotStart?: ReactNode;
  className?: string;
  /** Removes the file. Provide it to render a remove button named after the file. */
  onRemove?: MouseEventHandler<HTMLButtonElement>;
  /** Retries the file. Provide it to render a retry button while `status` is `error`. */
  onRetry?: MouseEventHandler<HTMLButtonElement>;
  /** Hides the remove and retry buttons, such as while the form is submitting. */
  disabled?: boolean;
  size?: AttachmentProps['size'];
}

const ATTACHMENT_STATUS: Record<FileTagStatus, AttachmentProps['status']> = {
  success: 'success',
  error: 'error',
  pending: undefined,
  idle: undefined,
};

/**
 * Shows a selected or uploaded file as a KUI `Attachment`, with remove and retry buttons when
 * their handlers are given. Without a file name it shows `noFileText` instead.
 * Wrap several of them in a list (`ul`/`li`) so assistive technology announces the count.
 */
export const FileTag: FC<FileTagProps> = ({
  fileName,
  status,
  description,
  noFileText = 'No file detected',
  className,
  required,
  onNoFileClick,
  slotStart,
  disabled,
  onRemove,
  onRetry,
  size,
}) => {
  if (fileName) {
    return (
      <Attachment
        className={className}
        size={size}
        status={status ? ATTACHMENT_STATUS[status] : undefined}
        slotMedia={slotStart}
        slotDescription={description}
        onRemove={disabled ? undefined : onRemove}
        onRetry={disabled ? undefined : onRetry}
      >
        {fileName}
      </Attachment>
    );
  }

  const missingFileNameChip = required ? (
    <p className="text-feedback-danger">{noFileText}</p>
  ) : (
    <Flex gap="density-sm">{noFileText}</Flex>
  );
  if (onNoFileClick) {
    return (
      <Button kind="tertiary" onClick={onNoFileClick} className={`h-auto p-0 ${className ?? ''}`}>
        {missingFileNameChip}
      </Button>
    );
  }
  return <div className={className}>{missingFileNameChip}</div>;
};
