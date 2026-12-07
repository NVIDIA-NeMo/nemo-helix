// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetOutputsPage,
  FilesListFilesetFilesParams,
  FilesListFilesetsParams,
  ListFilesetFilesResponse,
} from '@nemo/sdk/generated/platform/schema';

export type ListFilesets = (
  workspace: string,
  params?: FilesListFilesetsParams,
  signal?: AbortSignal
) => Promise<FilesetOutputsPage>;

export type RetrieveFileset = (
  workspace: string,
  name: string,
  signal?: AbortSignal
) => Promise<FilesetOutput>;

export type ListFilesetFiles = (
  workspace: string,
  name: string,
  params?: FilesListFilesetFilesParams,
  signal?: AbortSignal
) => Promise<ListFilesetFilesResponse>;

export type UploadFilesetFile = (
  workspace: string,
  name: string,
  path: string,
  body: Blob,
  signal?: AbortSignal
) => Promise<FilesetFileOutput>;

export type DownloadFilesetFile = (
  workspace: string,
  name: string,
  path: string,
  signal?: AbortSignal
) => Promise<Blob>;

// Mirrors Studio's `getDatasetFileContentQueryKey`, so its content invalidations reach previews.
export const getFilesetFileContentQueryKey = (workspace: string, name: string, path: string) =>
  ['fileset-content', workspace, name, path] as const;

// Mirror the SDK keys so Studio's invalidations reach these queries, without bundling the SDK
// fetch client into the plugin surface.
export const getFilesetsQueryKey = (workspace: string) =>
  [`/apis/files/v2/workspaces/${workspace}/filesets`] as const;

export const getFilesetQueryKey = (workspace: string, name: string) =>
  [`/apis/files/v2/workspaces/${workspace}/filesets/${name}`] as const;

export const getFilesetFilesQueryKey = (workspace: string, name: string) =>
  [`/apis/files/v2/workspaces/${workspace}/filesets/${name}/files`] as const;
