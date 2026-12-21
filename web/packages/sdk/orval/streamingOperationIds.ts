// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isRecord } from './utils';

const STREAMING_MEDIA_TYPES = new Set(['application/x-ndjson', 'text/event-stream']);

const isSuccessStatus = (status: string): boolean => /^2\d\d$/.test(status);

const streamsOnly = (response: unknown): boolean => {
  if (!isRecord(response) || !isRecord(response.content)) {
    return false;
  }
  const mediaTypes = Object.keys(response.content);
  return (
    mediaTypes.length > 0 &&
    mediaTypes.every((mediaType) => STREAMING_MEDIA_TYPES.has(mediaType.toLowerCase()))
  );
};

const isStreamingOperation = (operation: unknown): boolean => {
  if (!isRecord(operation) || !isRecord(operation.responses)) {
    return false;
  }
  const successResponses = Object.entries(operation.responses)
    .filter(([status]) => isSuccessStatus(status))
    .map(([, response]) => response);
  return successResponses.length > 0 && successResponses.every(streamsOnly);
};

export const streamingOperationIds = (spec: unknown): string[] => {
  if (!isRecord(spec) || !isRecord(spec.paths)) {
    return [];
  }
  return Object.values(spec.paths)
    .filter(isRecord)
    .flatMap((pathItem) => Object.values(pathItem))
    .filter(isStreamingOperation)
    .flatMap((operation) =>
      isRecord(operation) && typeof operation.operationId === 'string'
        ? [operation.operationId]
        : []
    );
};
