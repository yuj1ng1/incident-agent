import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Link, MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';
import { App } from '../src/App';
import type { OperatorPermission, SessionDetail, SessionStreamEvent } from '../src/api/types';
import { detail, incident, json, runbookCitation, session } from './fixtures';

const credential = 'synthetic-investigate-credential-1234';
const requestId = 'req-fixture';
const pending: SessionDetail = {
  ...detail, session: { ...session, status: 'WAITING_HUMAN', state_version: 9 },
  human_requests: [{
    request_id: requestId, status: 'pending', question: '请确认近期是否切换入口流量。',
    created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 600_000).toISOString(),
  }],
};

function workbench(path: string) {
  return render(<MemoryRouter initialEntries={[path]}>
    <Link to="/sessions/ses-next">切换测试 Session</Link><App />
  </MemoryRouter>);
}

function streamingResponse(stream: ReadableStream<Uint8Array> = new ReadableStream()) {
  return new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } });
}

async function connect() {
  fireEvent.change(await screen.findByLabelText('本地操作凭据'), { target: { value: credential } });
  fireEvent.click(screen.getByRole('button', { name: '连接操作身份' }));
}

const operator = (permissions: OperatorPermission[] = ['investigate']) => json({ actor: 'fixture-operator', permissions });
const overrideBody = (init?: RequestInit) => JSON.parse(String(init?.body));

it('gates Incident start on investigate, prevents a double submit and retries the same command after a transport failure', async () => {
  const posts: unknown[] = [];
  let failFirst!: (error: Error) => void;
  const firstPost = new Promise<Response>((_resolve, reject) => { failFirst = reject; });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/operator')) return operator();
    if (url.endsWith('/investigations')) {
      const body = overrideBody(init);
      posts.push(body);
      if (posts.length === 1) return firstPost;
      return json({ ...body, incident_id: incident.incident_id, session_id: session.session_id }, 201);
    }
    if (url.endsWith('/signals')) return json({ window: null, metrics: [], logs: { entries: [] } });
    return json(incident);
  }));
  workbench('/incidents/inc-fixture');
  const button = await screen.findByRole('button', { name: '发起调查' });
  expect(button).toBeDisabled();
  await connect();
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  fireEvent.click(button);
  expect(posts).toHaveLength(1);
  await act(async () => { failFirst(new Error('transport stopped')); });
  expect(await screen.findByRole('alert')).toHaveTextContent('可重试同一操作');
  fireEvent.click(button);
  expect(await screen.findByRole('link', { name: '进入 Session' })).toHaveAttribute('href', '/sessions/ses-fixture');
  expect(posts).toEqual([posts[0], posts[0]]);
});

it.each([
  ['active_session_exists', '已有活跃调查'],
  ['incident_model_budget_exhausted', '模型调用额度已用尽'],
])('shows the Incident rejection %s in Chinese', async (code, message) => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/operator')) return operator();
    if (url.endsWith('/investigations')) return json({ detail: code }, 409);
    if (url.endsWith('/signals')) return json({ window: null, metrics: [], logs: { entries: [] } });
    return json(incident);
  }));
  workbench('/incidents/inc-fixture');
  await connect();
  const button = screen.getByRole('button', { name: '发起调查' });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  expect(await screen.findByRole('alert')).toHaveTextContent(message);
});

it('keeps the reply disabled for a Remediation-only identity and explains disabled write authentication', async () => {
  let canConnect = true;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith('/operator')) return canConnect ? operator(['request']) : json({ detail: 'write_auth_not_configured' }, 503);
    if (url.endsWith('/events')) return streamingResponse();
    return json(pending);
  });
  vi.stubGlobal('fetch', fetch);
  workbench('/sessions/ses-fixture');
  expect(await screen.findByRole('button', { name: '提交回复' })).toBeDisabled();
  await connect();
  expect(await screen.findByText('当前操作身份缺少 investigate 权限。')).toBeInTheDocument();
  expect(screen.getByLabelText('调查回复')).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: '断开操作身份' }));
  canConnect = false;
  await connect();
  expect(await screen.findByRole('alert')).toHaveTextContent('后端尚未配置操作授权');
  expect(fetch.mock.calls.some(([url]) => url.endsWith('/answer'))).toBe(false);
});

it('submits the current state version once and keeps its command and version on an ambiguous retry', async () => {
  const posts: Record<string, unknown>[] = [];
  let failFirst!: (error: Error) => void;
  const firstPost = new Promise<Response>((_resolve, reject) => { failFirst = reject; });
  let version = pending.session.state_version;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/operator')) return operator();
    if (url.endsWith('/events')) return streamingResponse();
    if (url.endsWith('/answer')) {
      const body = overrideBody(init);
      posts.push(body);
      if (posts.length === 1) return firstPost;
      return json({ command_id: body.command_id, session_id: session.session_id, request_id: requestId }, 202);
    }
    return json({ ...pending, session: { ...pending.session, state_version: version } });
  }));
  workbench('/sessions/ses-fixture');
  await connect();
  const textarea = screen.getByLabelText('调查回复');
  await waitFor(() => expect(textarea).toBeEnabled());
  expect(screen.getByText('回答仅作为调查补充线索，不授权任何正式修复动作。')).toBeInTheDocument();
  fireEvent.change(textarea, { target: { value: '流量未切换。' } });
  const button = screen.getByRole('button', { name: '提交回复' });
  fireEvent.click(button);
  fireEvent.submit(textarea.closest('form')!);
  expect(posts).toEqual([{ command_id: expect.any(String), text: '流量未切换。', expected_version: 9 }]);
  await act(async () => { failFirst(new Error('lost response')); });
  await screen.findByText(/操作结果尚未确认/);
  version = 10;
  await waitFor(() => expect(screen.getByRole('button', { name: '刷新数据' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
  expect(textarea).toHaveValue('流量未切换。');
  fireEvent.click(button);
  expect(await screen.findByText('回复已提交，等待 Worker 处理。')).toBeInTheDocument();
  expect(posts).toEqual([posts[0], posts[0]]);
});

it.each([
  [401, 'operator_authentication_failed', '操作凭据无效'],
  [403, 'operator_permission_denied', '当前身份没有此操作的权限'],
  [409, 'human_request_expired', '该人工请求已过期'],
  [409, 'command_state_version_conflict', '调查版本已变化'],
  [422, 'invalid_request', '调查操作参数无效'],
])('shows safe Chinese reply feedback for %s %s', async (status, code, message) => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/operator')) return operator();
    if (url.endsWith('/events')) return streamingResponse();
    if (url.endsWith('/answer')) return json({ detail: code, raw: 'private fixture text' }, status);
    return json(pending);
  }));
  workbench('/sessions/ses-fixture');
  await connect();
  const textarea = screen.getByLabelText('调查回复');
  await waitFor(() => expect(textarea).toBeEnabled());
  fireEvent.change(textarea, { target: { value: '合成调查线索' } });
  fireEvent.click(screen.getByRole('button', { name: '提交回复' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(message);
  expect(textarea).toHaveValue('合成调查线索');
  expect(screen.queryByText('private fixture text')).not.toBeInTheDocument();
});

it('opens SSE after the snapshot, refreshes detail without unmounting it, and aborts on session change and unmount', async () => {
  const streams: { signal: AbortSignal; cancel: ReturnType<typeof vi.fn> }[] = [];
  const order: string[] = [];
  let snapshot = detail;
  let writer!: ReadableStreamDefaultController<Uint8Array>;
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    order.push(new URL(url).pathname);
    if (url.endsWith('/events')) {
      const cancel = vi.fn();
      streams.push({ signal: init.signal!, cancel });
      return streamingResponse(new ReadableStream<Uint8Array>({ start: value => { writer = value; }, cancel }));
    }
    if (url.endsWith('/ses-next')) return json({ ...detail, session: { ...session, session_id: 'ses-next', service: 'next-service' } });
    return json(snapshot);
  });
  vi.stubGlobal('fetch', fetch);
  const { unmount } = workbench('/sessions/ses-fixture');
  await screen.findByText('实时连接已接通');
  expect(order.slice(0, 2)).toEqual(['/api/sessions/ses-fixture', '/api/sessions/ses-fixture/events']);
  const banner = screen.getByRole('heading', { name: 'fixture-service' });
  snapshot = pending;
  const event: SessionStreamEvent = {
    event_id: 'evt-live', sequence: 12, cursor: 'v1:0:12', session_id: session.session_id,
    event_type: 'checkpoint_saved', timestamp: session.updated_at, actor: 'runtime', phase: 'waiting_human',
    summary: '已保存实时检查点', session_status: 'WAITING_HUMAN', metadata: {},
    tool_summaries: [{ observation_id: 'obs-fixture', tool_name: 'query_metrics', status: 'ok', service: null,
      metric: null, summary: '合成指标摘要', observed_at: null }],
    runbook_citations: [runbookCitation], pending_human_requests: pending.human_requests,
  };
  await act(async () => {
    writer.enqueue(new TextEncoder().encode(`id: ${event.cursor}\nevent: session_event\ndata: ${JSON.stringify(event)}\n\n`));
    const later = { ...event, event_id: 'evt-later', sequence: 13, cursor: 'v1:0:12-13', summary: '已保存后续检查点' };
    writer.enqueue(new TextEncoder().encode(`id: ${later.cursor}\nevent: session_event\ndata: ${JSON.stringify(later)}\n\n`));
  });
  expect(await screen.findByText(pending.human_requests[0].question)).toBeInTheDocument();
  expect(screen.getByRole('heading', { name: 'fixture-service' })).toBe(banner);
  const timeline = await screen.findByRole('list', { name: '调查事件时间线' });
  expect(within(timeline).getByText('合成指标摘要')).toBeInTheDocument();
  expect(within(timeline).getByText('已保存后续检查点')).toBeInTheDocument();
  expect(within(timeline).getByRole('link')).toHaveAttribute('href', expect.stringContaining('start=4'));
  fireEvent.click(screen.getByRole('link', { name: '切换测试 Session' }));
  await screen.findByRole('heading', { name: 'next-service' });
  await waitFor(() => expect(streams).toHaveLength(2));
  expect(streams[0].signal.aborted).toBe(true);
  expect(streams[0].cancel).toHaveBeenCalledTimes(1);
  expect(screen.queryByText('已保存实时检查点')).not.toBeInTheDocument();
  unmount();
  expect(streams[1].signal.aborted).toBe(true);
  expect(streams[1].cancel).toHaveBeenCalledTimes(1);
});

it('does not abort an investigation start submitted immediately after operator connect commits', async () => {
  const signals: AbortSignal[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/operator')) return operator();
    if (url.endsWith('/investigations')) {
      signals.push(init!.signal!);
      const body = overrideBody(init);
      return json({ ...body, incident_id: incident.incident_id, session_id: session.session_id }, 201);
    }
    if (url.endsWith('/signals')) return json({ window: null, metrics: [], logs: { entries: [] } });
    return json(incident);
  }));
  workbench('/incidents/inc-fixture');
  const button = await screen.findByRole('button', { name: '发起调查' });
  fireEvent.change(await screen.findByLabelText('本地操作凭据'), { target: { value: credential } });
  const committed = new Promise<void>(resolve => {
    const observer = new MutationObserver(() => {
      if (screen.queryByRole('button', { name: '断开操作身份' })) {
        observer.disconnect();
        resolve();
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
  });
  fireEvent.click(screen.getByRole('button', { name: '连接操作身份' }));
  await committed;
  fireEvent.click(button);
  expect(await screen.findByRole('link', { name: '进入 Session' })).toHaveAttribute('href', '/sessions/ses-fixture');
  expect(signals).toHaveLength(1);
  expect(signals[0].aborted).toBe(false);
});
