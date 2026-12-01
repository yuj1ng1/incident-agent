// @vitest-environment node
import { afterEach, expect, it, vi } from 'vitest';
import { readSseFrames, streamSessionEvents, type SessionStreamPosition } from '../src/api/sessionEvents';
import type { SessionStreamEvent } from '../src/api/types';

const encoder = new TextEncoder();

function streamed(bytes: Uint8Array[], close = true, cancel = () => {}) {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of bytes) controller.enqueue(chunk);
      if (close) controller.close();
    },
    cancel,
  });
}

function streamResponse(body: ReadableStream<Uint8Array>) {
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } });
}

function eventFrame(event: SessionStreamEvent, cursor = event.cursor) {
  return `id: ${cursor}\nevent: session_event\ndata: ${JSON.stringify({ ...event, cursor })}\n\n`;
}

const first: SessionStreamEvent = {
  event_id: 'evt-first', cursor: 'v1:0:12', sequence: 12, session_id: 'ses-test',
  event_type: 'checkpoint_saved', timestamp: '2026-11-30T00:00:00Z', actor: 'runtime',
  summary: '检查点已保存', session_status: 'WAITING_HUMAN', phase: null,
  tool_summaries: [], runbook_citations: [], pending_human_requests: [], metadata: {},
};

afterEach(() => vi.useRealTimers());

it('reads comments, mixed line endings, multibyte characters and split data without accepting a torn frame', async () => {
  const data = encoder.encode('\uFEFF: comment\r\nevent: session_event\r\nid: v1:0:1\r\ndata: {"内容":\rdata: "已保存"}\n\n'
    + 'event: heartbeat\nid: v1:1:\ndata: {"heartbeat":true}\r\r'
    + 'id: v1:2:\ndata: partial');
  const output = [];
  const stream = streamed(Array.from(data, byte => Uint8Array.of(byte)));
  for await (const frame of readSseFrames(stream, new AbortController().signal)) output.push(frame);
  expect(output).toEqual([
    { name: 'session_event', id: 'v1:0:1', data: '{"内容":\n"已保存"}' },
    { name: 'heartbeat', id: 'v1:1:', data: '{"heartbeat":true}' },
  ]);
  expect(stream.locked).toBe(false);
});

it('sends credentials and heartbeat cursor in headers, deduplicates by event ID and accepts a late lower sequence', async () => {
  vi.useFakeTimers();
  const heartbeatCursor = 'v1:10:12';
  const heartbeat = `id: ${heartbeatCursor}\nevent: heartbeat\ndata: ${JSON.stringify({
    server_time: first.timestamp, cursor: heartbeatCursor, session_status: first.session_status,
  })}\n\n`;
  const late = { ...first, sequence: 11, event_id: 'evt-late', cursor: 'v1:10:11-12' };
  const openStream = streamed([encoder.encode(eventFrame(first, heartbeatCursor) + eventFrame(late))], false);
  const fetch = vi.fn()
    .mockResolvedValueOnce(streamResponse(streamed([encoder.encode(eventFrame(first) + heartbeat)])))
    .mockResolvedValueOnce(streamResponse(openStream));
  vi.stubGlobal('fetch', fetch);
  const controller = new AbortController();
  const position: SessionStreamPosition = { seenEventIds: new Set() };
  const onConnection = vi.fn();
  const onEvent = vi.fn();
  const subscription = streamSessionEvents(first.session_id, {
    token: 'fixture-operator-credential', signal: controller.signal, position,
    onEvent, onHeartbeat: vi.fn(), onConnection,
  });
  await vi.advanceTimersByTimeAsync(0);
  expect(onEvent.mock.calls.map(([event]) => event.event_id)).toEqual(['evt-first']);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toMatch(/\/api\/sessions\/ses-test\/events$/);
  expect(fetch.mock.calls[0][1].headers.Authorization).toBe('Bearer fixture-operator-credential');
  expect(onConnection).toHaveBeenCalledWith(expect.objectContaining({ phase: 'reconnecting' }));
  await vi.advanceTimersByTimeAsync(500);
  expect(fetch.mock.calls[1][1].headers['Last-Event-ID']).toBe(heartbeatCursor);
  expect(onEvent.mock.calls.map(([event]) => event.event_id)).toEqual(['evt-first', 'evt-late']);
  expect(position.lastEventId).toBe(late.cursor);
  controller.abort();
  await subscription;
  expect(openStream.locked).toBe(false);
});

it('applies bounded exponential retries and aborts a scheduled retry', async () => {
  vi.useFakeTimers();
  const started: number[] = [];
  const startedAt = Date.now();
  const fetch = vi.fn(async () => {
    started.push(Date.now() - startedAt);
    throw new TypeError('transport failed');
  });
  vi.stubGlobal('fetch', fetch);
  const controller = new AbortController();
  const subscription = streamSessionEvents(first.session_id, {
    token: '', signal: controller.signal, position: { seenEventIds: new Set() },
    onEvent: vi.fn(), onHeartbeat: vi.fn(), onConnection: vi.fn(),
  });
  await vi.advanceTimersByTimeAsync(24_000);
  expect(started).toEqual([0, 500, 1500, 3500, 7500, 15500, 23500]);
  controller.abort();
  await subscription;
  await vi.advanceTimersByTimeAsync(16_000);
  expect(fetch).toHaveBeenCalledTimes(7);
});
