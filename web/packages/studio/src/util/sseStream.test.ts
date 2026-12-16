// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  parseSseEvent,
  readSseStream,
  type SseConnect,
  type SseEvent,
  streamSse,
} from '@studio/util/sseStream';

describe('parseSseEvent', () => {
  it('parses data and id, stripping the single leading space', () => {
    expect(parseSseEvent('id: 11\ndata: {"m":2}')).toEqual({ data: '{"m":2}', id: '11' });
  });

  it('skips blank lines and keepalive comments', () => {
    expect(parseSseEvent(': keepalive 2026-06-03\n')).toEqual({ data: '' });
  });

  it('joins multiple data fields with newlines', () => {
    expect(parseSseEvent('data: line1\ndata: line2')).toEqual({ data: 'line1\nline2' });
  });

  it('tolerates CRLF line endings', () => {
    expect(parseSseEvent('id: 3\r\ndata: hi\r')).toEqual({ data: 'hi', id: '3' });
  });

  it('keeps the event name', () => {
    expect(parseSseEvent('event: done\ndata: ')).toEqual({ data: '', event: 'done' });
  });

  it('keeps a leading empty data line', () => {
    expect(parseSseEvent('data:\ndata: x')).toEqual({ data: '\nx' });
  });
});

const chunkedBody = (chunks: string[]): ReadableStream<Uint8Array> =>
  new ReadableStream<Uint8Array>({
    start(controller) {
      const encoder = new TextEncoder();
      chunks.forEach((chunk) => controller.enqueue(encoder.encode(chunk)));
      controller.close();
    },
  });

const readAll = async (
  chunks: string[],
  options?: Parameters<typeof readSseStream>[2]
): Promise<SseEvent[]> => {
  const received: SseEvent[] = [];
  await readSseStream(
    chunkedBody(chunks),
    (event) => {
      received.push(event);
    },
    options
  );
  return received;
};

describe('readSseStream', () => {
  it('joins an event split across reads', async () => {
    const received = await readAll(['event: cu', 'stom\ndata: {"a"', ':1}\n', '\n']);

    expect(received).toEqual([{ event: 'custom', data: '{"a":1}' }]);
  });

  it('finds a CRLF boundary split across reads', async () => {
    const received = await readAll(['data: one\r\n\r', '\ndata: two\r\n\r\n']);

    expect(received.map((event) => event.data)).toEqual(['one', 'two']);
  });

  it('drops a trailing event without a blank line by default', async () => {
    const received = await readAll(['data: one\n\n', 'event: done\ndata: two']);

    expect(received.map((event) => event.data)).toEqual(['one']);
  });

  it('flushes a trailing event without a blank line when asked', async () => {
    const received = await readAll(['data: one\n\n', 'event: done\ndata: two'], {
      flushIncompleteEvent: true,
    });

    expect(received).toEqual([{ data: 'one' }, { event: 'done', data: 'two' }]);
  });

  it('stops and cancels the body when onEvent returns false', async () => {
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('data: one\n\ndata: two\n\n'));
      },
      cancel,
    });
    const received: string[] = [];

    await readSseStream(body, (event) => {
      received.push(event.data);
      return false;
    });

    expect(received).toEqual(['one']);
    expect(cancel).toHaveBeenCalled();
    expect(body.locked).toBe(false);
  });

  it('does not cancel a body that ended normally', async () => {
    const cancel = vi.fn();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('data: one\n\n'));
        controller.close();
      },
      cancel,
    });

    await readSseStream(body, () => true);

    expect(cancel).not.toHaveBeenCalled();
  });
});

const sseResponse = (body: string): Response => {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(body));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'content-type': 'text/event-stream' },
  });
};

describe('streamSse', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('emits one event per data block and tracks ids', async () => {
    const body = 'id: 6\ndata: {"m":1}\n\n: keepalive\n\nid: 11\ndata: {"m":2}\n\n';
    const connect = vi.fn<SseConnect>(async () => sseResponse(body));

    const controller = new AbortController();
    const received: SseEvent[] = [];
    await streamSse(connect, {
      signal: controller.signal,
      onEvent: (event) => {
        received.push(event);
        if (received.length === 2) {
          controller.abort();
        }
      },
    });

    expect(received.map((e) => e.data)).toEqual(['{"m":1}', '{"m":2}']);
    expect(received.map((e) => e.id)).toEqual(['6', '11']);
  });

  it('asks for an event stream and resumes with Last-Event-ID on reconnect', async () => {
    const connect = vi
      .fn<SseConnect>()
      .mockResolvedValueOnce(sseResponse('id: 6\ndata: {"m":1}\n\n'))
      .mockResolvedValueOnce(sseResponse('id: 11\ndata: {"m":2}\n\n'));

    const controller = new AbortController();
    const received: SseEvent[] = [];
    await streamSse(connect, {
      signal: controller.signal,
      onEvent: (event) => {
        received.push(event);
        if (received.length === 2) {
          controller.abort();
        }
      },
    });

    expect(received.map((e) => e.data)).toEqual(['{"m":1}', '{"m":2}']);
    expect(connect.mock.calls[0]?.[0]).toEqual({ Accept: 'text/event-stream' });
    expect(connect.mock.calls[0]?.[1]).toBe(controller.signal);
    expect(connect.mock.calls[1]?.[0]).toEqual({
      Accept: 'text/event-stream',
      'Last-Event-ID': '6',
    });
  });

  it('sends initialLastEventId on the first connect to bridge a tail handoff', async () => {
    const connect = vi.fn<SseConnect>(async () => sseResponse('id: 42\ndata: {"m":1}\n\n'));

    const controller = new AbortController();
    await streamSse(connect, {
      signal: controller.signal,
      initialLastEventId: '40',
      onEvent: () => controller.abort(),
    });

    expect(connect.mock.calls[0]?.[0]['Last-Event-ID']).toBe('40');
  });

  it('reports each successful connect but not a failed one', async () => {
    vi.useFakeTimers();
    const connect = vi
      .fn<SseConnect>()
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(sseResponse('id: 1\ndata: {"m":1}\n\n'));
    const onOpen = vi.fn();
    const onError = vi.fn();

    const controller = new AbortController();
    const run = streamSse(connect, {
      signal: controller.signal,
      onOpen,
      onError,
      onEvent: () => controller.abort(),
    });
    await vi.advanceTimersByTimeAsync(1000);
    await run;

    expect(onError).toHaveBeenCalledTimes(1);
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it('does not retry on a fatal 4xx status', async () => {
    const connect = vi.fn<SseConnect>(async () => new Response(null, { status: 404 }));

    const controller = new AbortController();
    let errorCalls = 0;
    await streamSse(connect, {
      signal: controller.signal,
      onEvent: () => {},
      onError: () => {
        errorCalls += 1;
      },
    });

    expect(connect).toHaveBeenCalledTimes(1);
    expect(errorCalls).toBe(1);
  });
});
