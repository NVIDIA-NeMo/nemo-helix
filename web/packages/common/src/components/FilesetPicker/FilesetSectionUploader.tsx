// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFileContentQueryKey,
  getFilesetFilesQueryKey,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import type { FilesetFileSectionUpload } from '@nemo/common/src/components/FilesetPicker/types';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import { Close } from '@nemo/icons/icons';
import { Button, type FileUploadItem, Text, Upload } from '@nvidia/foundations-react-core';
import { useQueryClient } from '@tanstack/react-query';
import { AxiosError } from 'axios';
import { type FC, useEffect, useRef, useState } from 'react';

export interface FilesetSectionUploaderProps {
  workspace: string;
  filesetName: string;
  filesLabel: string;
  upload: FilesetFileSectionUpload;
  existingPaths: ReadonlySet<string>;
  uploadFile: UploadFilesetFile;
  onUploadingChange: (uploading: boolean) => void;
  onAnnounce: (message: string) => void;
  onUploaded: (path: string) => void;
  onClose: () => void;
}

const isUploading = (item: FileUploadItem) => item.status === 'uploading';

const UPLOAD_FAILED =
  'Upload failed. Check that the file is readable and its destination is available, then retry.';

function uploadErrorMessage(error: unknown): string {
  if (error instanceof AxiosError) {
    const detail: unknown = error.response?.data?.detail;
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }
  }
  return UPLOAD_FAILED;
}

export const FilesetSectionUploader: FC<FilesetSectionUploaderProps> = ({
  workspace,
  filesetName,
  filesLabel,
  upload,
  existingPaths,
  uploadFile,
  onUploadingChange,
  onAnnounce,
  onUploaded,
  onClose,
}) => {
  const queryClient = useQueryClient();
  const [items, setItems] = useState<FileUploadItem[]>([]);
  const itemsRef = useRef<FileUploadItem[]>([]);
  const controllersRef = useRef(new Map<string, AbortController>());
  const containerRef = useRef<HTMLDivElement>(null);
  const onUploadingChangeRef = useRef(onUploadingChange);
  onUploadingChangeRef.current = onUploadingChange;

  // Unmounting (closing, switching filesets) has no event handler, so cancel running uploads here
  // and release the parent's uploading lock, which the aborted uploads won't report.
  useEffect(() => {
    const controllers = controllersRef.current;
    return () => {
      for (const controller of controllers.values()) {
        controller.abort();
      }
      if (itemsRef.current.some(isUploading)) {
        onUploadingChangeRef.current(false);
      }
    };
  }, []);

  const uploading = items.some(isUploading);

  // The file input unmounts while uploading, so move focus to the item actions instead of the page.
  useEffect(() => {
    const container = containerRef.current;
    if (!container || (document.activeElement && document.activeElement !== document.body)) {
      return;
    }
    const target = uploading
      ? container.querySelector<HTMLElement>('[data-upload-action="remove"]')
      : container.querySelector<HTMLElement>('input[type="file"]');
    target?.focus();
  }, [uploading]);

  const updateItems = (change: (current: FileUploadItem[]) => FileUploadItem[]) => {
    const wasUploading = itemsRef.current.some(isUploading);
    const next = change(itemsRef.current);
    itemsRef.current = next;
    setItems(next);
    const nowUploading = next.some(isUploading);
    if (nowUploading !== wasUploading) {
      onUploadingChange(nowUploading);
    }
    return next;
  };

  const removeItem = (id: string) =>
    updateItems((current) => current.filter((item) => item.id !== id));

  const getRefusal = (item: FileUploadItem, cards: readonly FileUploadItem[]) => {
    if (!isAcceptedFileType(item.file.name, upload.acceptedFileExtensions)) {
      return `Choose a ${upload.acceptedFileExtensions?.join(' or ')} file.`;
    }
    const others = cards.filter((other) => other.id !== item.id && other.status !== 'error');
    if (upload.multiple === false && others.length > 0) {
      return 'Only one file can be uploaded here.';
    }
    const destination = upload.destinationPath(item.file.name);
    const queued = others.some((other) => upload.destinationPath(other.file.name) === destination);
    if (existingPaths.has(destination) || queued) {
      return `${destination} already exists or is selected. Choose a different filename or dataset.`;
    }
    return undefined;
  };

  const refreshListing = () =>
    queryClient.invalidateQueries({ queryKey: getFilesetFilesQueryKey(workspace, filesetName) });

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
      onUploaded(destination);
      void queryClient.invalidateQueries({
        queryKey: getFilesetFileContentQueryKey(workspace, filesetName, destination),
      });
      if (controller.signal.aborted) {
        void refreshListing();
        return;
      }
      await refreshListing();
      if (controller.signal.aborted) {
        return;
      }
      const remaining = removeItem(item.id);
      onAnnounce(`${destination} uploaded.`);
      if (remaining.length === 0) {
        onClose();
      }
    } catch (error) {
      if (controller.signal.aborted) {
        return;
      }
      const errorMessage = uploadErrorMessage(error);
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

  const startUploads = (picked: readonly FileUploadItem[]) => {
    const accepted: FileUploadItem[] = [];
    let refused = false;
    updateItems((current) => {
      let next = current;
      for (const item of picked) {
        const refusal = getRefusal(item, next);
        let queued: FileUploadItem = { ...item, status: 'uploading', errorMessage: undefined };
        if (refusal) {
          refused = true;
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
    if (refused) {
      onAnnounce('Some files could not be uploaded. Review the errors.');
    }
    for (const item of accepted) {
      void start(item);
    }
  };

  const cancel = (id: string) => {
    controllersRef.current.get(id)?.abort();
    removeItem(id);
  };

  const close = () => {
    for (const controller of controllersRef.current.values()) {
      controller.abort();
    }
    updateItems(() => []);
    onClose();
  };

  const extensions = upload.acceptedFileExtensions;

  return (
    <div ref={containerRef} className="flex flex-col gap-2 px-2 py-3">
      <Upload
        multiple
        listKind="card"
        showPreview
        accept={extensions?.join(',')}
        value={items}
        onValueChange={(next) => {
          const known = new Set(itemsRef.current.map((item) => item.id));
          const added = next.filter((item) => !known.has(item.id));
          if (added.length > 0) {
            startUploads(added);
          }
        }}
        onFileRemove={(item) => cancel(item.id)}
        onFileRetry={(item) => {
          const current = itemsRef.current.find((queued) => queued.id === item.id);
          if (current?.status === 'error') {
            startUploads([current]);
          }
        }}
        slotAnchor="Choose files"
        attributes={{ UploadInputElement: { 'aria-label': `Choose files for ${filesLabel}` } }}
        renderInput={(trigger) => {
          if (uploading) {
            return null;
          }
          return (
            <div className="relative [&>label]:pr-12">
              {trigger}
              <Button
                kind="tertiary"
                size="tiny"
                className="absolute top-2 right-2"
                aria-label="Close file upload"
                title="Close file upload"
                onClick={close}
              >
                <Close size="16" aria-hidden="true" />
              </Button>
            </div>
          );
        }}
      >
        {extensions && extensions.length > 0 ? (
          <Text kind="body/regular/sm">Accepts {extensions.join(' or ')}</Text>
        ) : null}
      </Upload>
    </div>
  );
};
