// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import {
  getFilesetFileContentQueryKey,
  getFilesetFilesQueryKey,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import type { FilesetFileSectionUpload } from '@nemo/common/src/components/FilesetPicker/types';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import { Close } from '@nemo/icons/icons';
import { Button, type FileUploadItem, Flex, Upload } from '@nvidia/foundations-react-core';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useEffect, useRef, useState } from 'react';

export interface FilesetSectionUploaderProps {
  workspace: string;
  filesetName: string;
  sectionLabel: string;
  upload: FilesetFileSectionUpload;
  existingPaths: ReadonlySet<string>;
  uploadFile: UploadFilesetFile;
  onUploadingChange: (uploading: boolean) => void;
  onClose: () => void;
}

const isUploading = (item: FileUploadItem) => item.status === 'uploading';

export const FilesetSectionUploader: FC<FilesetSectionUploaderProps> = ({
  workspace,
  filesetName,
  sectionLabel,
  upload,
  existingPaths,
  uploadFile,
  onUploadingChange,
  onClose,
}) => {
  const queryClient = useQueryClient();
  const [items, setItems] = useState<FileUploadItem[]>([]);
  const itemsRef = useRef<FileUploadItem[]>([]);
  const controllersRef = useRef(new Map<string, AbortController>());

  useEffect(() => {
    const controllers = controllersRef.current;
    return () => {
      for (const controller of controllers.values()) {
        controller.abort();
      }
    };
  }, []);

  const updateItems = (change: (current: FileUploadItem[]) => FileUploadItem[]) => {
    const wasUploading = itemsRef.current.some(isUploading);
    const next = change(itemsRef.current);
    itemsRef.current = next;
    setItems(next);
    const uploading = next.some(isUploading);
    if (uploading !== wasUploading) {
      onUploadingChange(uploading);
    }
    return next;
  };

  const removeItem = (id: string) =>
    updateItems((current) => current.filter((item) => item.id !== id));

  const getRefusal = (item: FileUploadItem, queue: readonly FileUploadItem[]) => {
    if (!isAcceptedFileType(item.file.name, upload.acceptedFileExtensions)) {
      return `Choose a ${upload.acceptedFileExtensions?.join(' or ')} file.`;
    }
    const destination = upload.destinationPath(item.file.name);
    const queued = queue.some(
      (other) =>
        other.id !== item.id &&
        other.status !== 'error' &&
        upload.destinationPath(other.file.name) === destination
    );
    if (existingPaths.has(destination) || queued) {
      return `A file already exists at ${destination}. Rename your file and try again.`;
    }
    return undefined;
  };

  const start = async (item: FileUploadItem) => {
    const controller = new AbortController();
    controllersRef.current.set(item.id, controller);
    const destination = upload.destinationPath(item.file.name);
    try {
      await uploadFile(
        workspace,
        filesetName,
        destination,
        item.file.slice(0, item.file.size, 'application/octet-stream'),
        controller.signal
      );
      void queryClient.invalidateQueries({
        queryKey: getFilesetFileContentQueryKey(workspace, filesetName, destination),
      });
      await queryClient.invalidateQueries({
        queryKey: getFilesetFilesQueryKey(workspace, filesetName),
      });
      const remaining = removeItem(item.id);
      if (remaining.length === 0 && !controller.signal.aborted) {
        onClose();
      }
    } catch (error) {
      if (controller.signal.aborted) {
        removeItem(item.id);
        return;
      }
      const fallback = "Couldn't upload the file. Try again.";
      const errorMessage = error instanceof Error ? getErrorMessage(error, fallback) : fallback;
      updateItems((current) =>
        current.map((queued) => {
          if (queued.id !== item.id) {
            return queued;
          }
          return { ...queued, status: 'error', errorMessage };
        })
      );
    } finally {
      controllersRef.current.delete(item.id);
    }
  };

  const queue = (picked: readonly FileUploadItem[]) => {
    const accepted: FileUploadItem[] = [];
    updateItems((current) => {
      let next = current;
      for (const item of picked) {
        const refusal = getRefusal(item, next);
        let queued: FileUploadItem = { ...item, status: 'uploading', errorMessage: undefined };
        if (refusal) {
          queued = { ...item, status: 'error', errorMessage: refusal };
        } else {
          accepted.push(queued);
        }
        if (next.some((existing) => existing.id === item.id)) {
          next = next.map((existing) => (existing.id === item.id ? queued : existing));
        } else {
          next = [...next, queued];
        }
      }
      return next;
    });
    for (const item of accepted) {
      void start(item);
    }
  };

  const close = () => {
    for (const controller of controllersRef.current.values()) {
      controller.abort();
    }
    updateItems(() => []);
    onClose();
  };

  const chooseLabel = `Choose ${sectionLabel.toLowerCase()} files`;
  const extensions = upload.acceptedFileExtensions;

  return (
    <Flex direction="col" gap="density-sm" className="px-3 pb-3">
      <Flex justify="end">
        <Button kind="tertiary" size="tiny" aria-label="Close file upload" onClick={close}>
          <Close size="16" aria-hidden="true" />
        </Button>
      </Flex>
      <Upload
        multiple
        listKind="card"
        showPreview={false}
        accept={extensions?.join(',')}
        value={items}
        onValueChange={(next) => {
          const known = new Set(itemsRef.current.map((item) => item.id));
          const added = next.filter((item) => !known.has(item.id));
          if (added.length > 0) {
            queue(added);
          }
        }}
        onFileRemove={(item) => {
          const controller = controllersRef.current.get(item.id);
          if (controller) {
            controller.abort();
            return;
          }
          removeItem(item.id);
        }}
        onFileRetry={(item) => queue([item])}
        slotAnchor={chooseLabel}
        attributes={{ UploadInputElement: { 'aria-label': chooseLabel } }}
      >
        {extensions && extensions.length > 0 ? `Accepts ${extensions.join(', ')}` : null}
      </Upload>
    </Flex>
  );
};
