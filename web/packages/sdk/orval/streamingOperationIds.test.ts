// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { streamingOperationIds } from './streamingOperationIds';

const operation = (operationId: string, mediaType: string) => ({
  operationId,
  responses: {
    '200': { content: { [mediaType]: {} } },
    '422': { content: { 'application/json': {} } },
  },
});

describe('streamingOperationIds', () => {
  it('picks operations that answer with NDJSON or server-sent events', () => {
    const spec = {
      paths: {
        '/preview': {
          parameters: [],
          post: operation('preview_post', 'application/x-ndjson'),
        },
        '/logs/stream': { get: operation('logs_stream_get', 'text/event-stream') },
        '/items': {
          get: operation('list_items_get', 'application/json'),
          delete: { operationId: 'delete_items', responses: { '204': { description: 'gone' } } },
        },
      },
    };

    expect(streamingOperationIds(spec)).toEqual(['preview_post', 'logs_stream_get']);
  });

  it('skips streams on error responses and success responses that also offer JSON', () => {
    const spec = {
      paths: {
        '/negotiated': {
          get: {
            operationId: 'negotiated_get',
            responses: {
              '200': { content: { 'application/json': {}, 'text/event-stream': {} } },
            },
          },
        },
        '/errors': {
          get: {
            operationId: 'errors_get',
            responses: {
              '200': { content: { 'application/json': {} } },
              '500': { content: { 'application/x-ndjson': {} } },
            },
          },
        },
      },
    };

    expect(streamingOperationIds(spec)).toEqual([]);
  });

  it('skips operations where only some success responses stream', () => {
    const spec = {
      paths: {
        '/mixed': {
          post: {
            operationId: 'mixed_post',
            responses: {
              '200': { content: { 'text/event-stream': {} } },
              '201': { content: { 'application/json': {} } },
            },
          },
        },
      },
    };

    expect(streamingOperationIds(spec)).toEqual([]);
  });

  it('picks operations where every success response streams', () => {
    const spec = {
      paths: {
        '/samples': {
          post: {
            operationId: 'samples_post',
            responses: {
              '200': { content: { 'application/x-ndjson': {} } },
              '201': { content: { 'application/x-ndjson': {} } },
            },
          },
        },
      },
    };

    expect(streamingOperationIds(spec)).toEqual(['samples_post']);
  });

  it('matches streaming media types case-insensitively', () => {
    const spec = {
      paths: {
        '/events': { get: operation('events_get', 'Text/Event-Stream') },
        '/rows': { post: operation('rows_post', 'Application/X-NDJSON') },
      },
    };

    expect(streamingOperationIds(spec)).toEqual(['events_get', 'rows_post']);
  });

  it('skips operations without success responses', () => {
    const spec = {
      paths: {
        '/broken': {
          get: {
            operationId: 'broken_get',
            responses: { '500': { content: { 'text/event-stream': {} } } },
          },
        },
      },
    };

    expect(streamingOperationIds(spec)).toEqual([]);
  });

  it('returns nothing for a spec without paths', () => {
    expect(streamingOperationIds({})).toEqual([]);
    expect(streamingOperationIds(null)).toEqual([]);
  });
});
