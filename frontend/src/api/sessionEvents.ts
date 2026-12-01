import { ApiError, apiBaseUrl, responseError } from './client';
import type { SessionStreamEvent, SessionStreamHeartbeat } from './types';

interface SseFrame { name: string; id?: string; data: string }

const MAX_FRAME_SIZE = 256 * 1024;
const STREAM_TIMEOUT_MS = 45_000;
const INITIAL_RETRY_MS = 500;
const MAX_RETRY_MS = 8_000;

export async function* readSseFrames(body: ReadableStream<Uint8Array>, signal: AbortSignal) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let name = 'message';
  let id: string | undefined;
  let data: string[] = [];
  let line = '';
  let skipLineFeed = false;
  let frameSize = 0;
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (done || signal.aborted) break;
      for (const character of decoder.decode(value, { stream: true })) {
        if (skipLineFeed) {
          skipLineFeed = false;
          if (character === '\n') continue;
        }
        if (++frameSize > MAX_FRAME_SIZE) throw new ApiError('实时事件超出大小上限。');
        if (character !== '\r' && character !== '\n') {
          line += character;
          continue;
        }

        skipLineFeed = character === '\r';
        if (line === '') {
          if (data.length) yield { name, id, data: data.join('\n') } satisfies SseFrame;
          if (signal.aborted) return;
          name = 'message'; id = undefined; data = []; frameSize = 0;
          continue;
        }

        const separator = line.indexOf(':');
        const field = separator === -1 ? line : line.slice(0, separator);
        const contents = separator === -1 ? '' : line.slice(separator + 1).replace(/^ /, '');
        if (field === 'data') data.push(contents);
        if (field === 'event') name = contents;
        if (field === 'id' && !contents.includes('\0')) id = contents;
        line = '';
      }
    }
    // A partial frame at EOF has no acknowledged cursor and will be replayed.
  } finally {
    signal.removeEventListener('abort', cancel);
    cancel();
    reader.releaseLock();
  }
}

export type StreamConnection = {
  phase: 'connecting' | 'connected' | 'reconnecting' | 'stopped';
  message?: string;
};

export interface SessionStreamPosition {
  lastEventId?: string;
  seenEventIds: Set<string>;
}

interface Subscription {
  token: string;
  signal: AbortSignal;
  position: SessionStreamPosition;
  onEvent: (event: SessionStreamEvent) => void;
  onHeartbeat: (event: SessionStreamHeartbeat) => void;
  onConnection: (connection: StreamConnection) => void;
}

function waitForRetry(delay: number, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', finish);
      resolve();
    };
    const timer = setTimeout(finish, delay);
    signal.addEventListener('abort', finish, { once: true });
    if (signal.aborted) finish();
  });
}

function validCursor(value: unknown): value is string {
  return typeof value === 'string' && /^[!-~]{1,2048}$/.test(value);
}

export async function streamSessionEvents(sessionId: string, subscription: Subscription) {
  const { token, signal, position, onEvent, onHeartbeat, onConnection } = subscription;
  let url: string;
  try {
    url = `${apiBaseUrl()}/api/sessions/${encodeURIComponent(sessionId)}/events`;
  } catch (failure) {
    onConnection({ phase: 'stopped', message: (failure as ApiError).message });
    return;
  }
  let retryMs = INITIAL_RETRY_MS;
  onConnection({ phase: 'connecting' });

  while (!signal.aborted) {
    const connection = new AbortController();
    const abort = () => connection.abort();
    signal.addEventListener('abort', abort, { once: true });
    let timeout = setTimeout(abort, STREAM_TIMEOUT_MS);
    let message = '实时连接已中断，正在续接。';
    try {
      const response = await fetch(url, {
        headers: {
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...(position.lastEventId ? { 'Last-Event-ID': position.lastEventId } : {}),
        },
        signal: connection.signal,
        credentials: 'omit',
        cache: 'no-store',
        redirect: 'error',
        referrerPolicy: 'no-referrer',
      });
      if (signal.aborted) return;
      if (!response.ok) throw await responseError(response);
      if (!response.body || response.headers.get('content-type')?.split(';')[0].trim() !== 'text/event-stream') {
        onConnection({ phase: 'stopped', message: '实时接口未返回事件流，请核对 API 与代理配置。' });
        return;
      }
      onConnection({ phase: 'connected' });
      for await (const frame of readSseFrames(response.body, connection.signal)) {
        if (!['session_event', 'heartbeat', 'stream_error'].includes(frame.name)) continue;
        clearTimeout(timeout);
        timeout = setTimeout(abort, STREAM_TIMEOUT_MS);
        if (frame.name === 'stream_error') throw new ApiError('实时事件暂不可读，正在续接。');
        if (frame.name === 'heartbeat') {
          const heartbeat: SessionStreamHeartbeat = JSON.parse(frame.data);
          if (frame.id !== undefined && (!validCursor(frame.id) || heartbeat.cursor !== frame.id)) {
            throw new ApiError('实时心跳的续接位置无效。');
          }
          if (frame.id) position.lastEventId = frame.id;
          retryMs = INITIAL_RETRY_MS;
          onHeartbeat(heartbeat);
          continue;
        }
        const event: SessionStreamEvent = JSON.parse(frame.data);
        if (!validCursor(frame.id) || event.cursor !== frame.id || event.session_id !== sessionId
          || typeof event.event_id !== 'string' || !event.event_id || !Number.isSafeInteger(event.sequence)
          || !Array.isArray(event.tool_summaries) || !Array.isArray(event.runbook_citations)
          || !Array.isArray(event.pending_human_requests) || !event.metadata) {
          throw new ApiError('收到无法识别的实时事件，正在续接。');
        }
        if (!position.seenEventIds.has(event.event_id)) {
          onEvent(event);
          position.seenEventIds.add(event.event_id);
        }
        // The cursor is opaque and can advance on a duplicate or on a heartbeat.
        position.lastEventId = frame.id;
      }
    } catch (failure) {
      if (signal.aborted) return;
      if (failure instanceof ApiError) {
        message = failure.message;
        if (failure.code === 'invalid_event_cursor' && position.lastEventId) {
          delete position.lastEventId;
        } else if (failure.status && [401, 403, 404, 422].includes(failure.status)) {
          onConnection({ phase: 'stopped', message });
          return;
        }
      }
    } finally {
      clearTimeout(timeout);
      abort();
      signal.removeEventListener('abort', abort);
    }
    if (signal.aborted) return;
    onConnection({ phase: 'reconnecting', message });
    await waitForRetry(retryMs, signal);
    retryMs = Math.min(MAX_RETRY_MS, retryMs * 2);
  }
}
