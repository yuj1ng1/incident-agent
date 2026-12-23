import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { ArrowRight } from 'lucide-react';
import { Link } from 'react-router-dom';
import { ApiError, operationErrorMessage, postJson } from '../api/client';
import type {
  AnswerHumanRequest, HumanAnswerReceipt, IncidentDetail, InvestigationStartReceipt,
  SessionDetail, SessionStreamEvent, StartInvestigationRequest,
} from '../api/types';
import { formatTime, recordPath } from '../lib/format';
import { OperatorAccess, useOperator } from './OperatorAccess';
import { EmptyState, Panel, StatusBadge } from './ui';

const ANSWER_LIMIT = 4000;

function useInvestigationCommand<Body extends StartInvestigationRequest, Receipt>(
  path: string, token: string, actor?: string,
) {
  const [syncedScope, setSyncedScope] = useState({ path, token });
  const [scopeVersion, setScopeVersion] = useState(0);
  const activeRequest = useRef<{ version: number; controller: AbortController } | null>(null);
  const latestScopeVersion = useRef(0);
  const mounted = useRef(true);
  const attempt = useRef<{ actor: string; key: string; body: Body } | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(null);

  if (syncedScope.path !== path || syncedScope.token !== token) {
    setSyncedScope({ path, token });
    setScopeVersion(scopeVersion + 1);
    setBusy(false);
    setFailure(null);
  }

  useLayoutEffect(() => {
    latestScopeVersion.current = scopeVersion;
    if (activeRequest.current && activeRequest.current.version !== scopeVersion) {
      activeRequest.current.controller.abort();
      activeRequest.current = null;
    }
  }, [scopeVersion]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      activeRequest.current?.controller.abort();
      activeRequest.current = null;
    };
  }, []);

  const submit = async (key: string, fields: Omit<Body, 'command_id'>, newAttempt = false) => {
    if (!token || !actor || activeRequest.current?.version === scopeVersion) return;
    if (newAttempt || attempt.current?.key !== key || attempt.current.actor !== actor) {
      attempt.current = { key, actor, body: { ...fields, command_id: crypto.randomUUID() } as Body };
    }
    const requestVersion = scopeVersion;
    if (activeRequest.current && activeRequest.current.version !== requestVersion) {
      activeRequest.current.controller.abort();
      activeRequest.current = null;
    }
    latestScopeVersion.current = requestVersion;
    const request = new AbortController();
    activeRequest.current = { version: requestVersion, controller: request };
    setBusy(true);
    setFailure(null);
    setReceipt(null);
    try {
      const result = await postJson<Receipt>(path, token, attempt.current.body, request.signal);
      if (mounted.current && requestVersion === latestScopeVersion.current && !request.signal.aborted) {
        setReceipt(result);
      }
    } catch (error) {
      if (mounted.current && requestVersion === latestScopeVersion.current && !request.signal.aborted) {
        const confirmed = error instanceof ApiError;
        if (confirmed && error.status && [401, 403, 404, 409, 422].includes(error.status)) {
          attempt.current = null;
        }
        setFailure(confirmed ? error : new ApiError('调查操作暂未确认，可重试同一操作。'));
      }
    } finally {
      if (activeRequest.current?.controller === request) {
        activeRequest.current = null;
        if (mounted.current && requestVersion === latestScopeVersion.current) {
          setBusy(false);
        }
      }
    }
  };

  return { busy, failure, receipt, submit };
}

function InvestigatePermission() {
  const { operator } = useOperator();
  if (!operator) return <p className="panel-footnote">请连接具有 investigate 权限的操作身份。</p>;
  if (!operator.permissions.includes('investigate')) {
    return <p className="panel-footnote">当前操作身份缺少 investigate 权限。</p>;
  }
  return null;
}

export function InvestigationStartPanel({ incident }: { incident: IncidentDetail }) {
  const { operator, token } = useOperator();
  const allowed = !!token && !!operator?.permissions.includes('investigate');
  const active = incident.status === 'investigating' && incident.alert_state === 'firing';
  const path = `/api/incidents/${encodeURIComponent(incident.incident_id)}/investigations`;
  const { busy, failure, receipt, submit } = useInvestigationCommand<StartInvestigationRequest, InvestigationStartReceipt>(
    path, token, operator?.actor,
  );

  return <Panel title="人工调查">
    <OperatorAccess />
    <InvestigatePermission />
    {!active && <p className="panel-footnote">告警处于触发中的 Incident 才可发起调查。</p>}
    <div className="investigation-action">
      {receipt ? <div className="investigation-action-row" role="status">
        <strong>调查已入队</strong>
        <Link className="text-link" to={recordPath('sessions', receipt.session_id)}>进入 Session<ArrowRight size={14} /></Link>
      </div> : <button className="button investigation-primary" type="button" disabled={!allowed || !active || busy}
        onClick={() => { if (allowed && active) void submit(incident.incident_id, {}); }}>
        {busy ? '正在发起…' : '发起调查'}
      </button>}
      {failure && <p role="alert" className="operation-error">{failure.message}</p>}
    </div>
  </Panel>;
}

type HumanRequest = SessionDetail['human_requests'][number];

function AnswerForm({ request, session, events, reload }: {
  request: HumanRequest; session: SessionDetail['session']; events: SessionStreamEvent[]; reload: () => void;
}) {
  const { operator, token } = useOperator();
  const permitted = !!token && !!operator?.permissions.includes('investigate');
  const allowed = permitted && ['WAITING_HUMAN', 'PAUSED'].includes(session.status);
  const path = `/api/sessions/${encodeURIComponent(session.session_id)}/human-requests/${encodeURIComponent(request.request_id)}/answer`;
  const { busy, failure, receipt, submit } = useInvestigationCommand<AnswerHumanRequest, HumanAnswerReceipt>(
    path, token, operator?.actor,
  );
  const [text, setText] = useState('');
  const [expired, setExpired] = useState(() => Date.parse(request.expires_at) <= Date.now());
  const textId = `answer-${request.request_id}`;

  useEffect(() => {
    const remaining = Date.parse(request.expires_at) - Date.now();
    setExpired(remaining <= 0);
    if (remaining <= 0) return;
    const timer = setTimeout(() => setExpired(true), remaining);
    return () => clearTimeout(timer);
  }, [request.expires_at]);

  const rejected = receipt && events.find(event => event.event_type === 'command_processed'
    && event.metadata.command_id === receipt.command_id && event.metadata.status === 'rejected');
  const blocked = !allowed || busy || expired;
  const send = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (blocked || !text.trim() || (receipt && !rejected)) return;
    if (Date.parse(request.expires_at) <= Date.now()) {
      setExpired(true);
      return;
    }
    void submit(text, { text, expected_version: session.state_version }, !!rejected);
  };

  if (receipt && !rejected) return <p role="status" className="investigation-receipt">回复已提交，等待 Worker 处理。</p>;
  if (expired) return <p className="panel-footnote request-footnote">该人工请求已过期，无法提交回复。</p>;
  return <form className="investigation-reply" onSubmit={send}>
    <label htmlFor={textId}>调查回复</label>
    <textarea id={textId} value={text} maxLength={ANSWER_LIMIT} required disabled={blocked} rows={3}
      aria-describedby={`${textId}-notice`} onChange={event => setText(event.target.value)} />
    <p id={`${textId}-notice`}>回答仅作为调查补充线索，不授权任何正式修复动作。</p>
    <div className="investigation-action-row">
      <button className="button investigation-primary" disabled={blocked || !text.trim()}>
        {busy ? '正在提交…' : '提交回复'}
      </button>
      {permitted && !allowed && <span>当前调查状态不接受回复。</span>}
      {failure?.status === 409 && <button className="button" type="button" onClick={reload}>刷新调查状态</button>}
    </div>
    {(failure || rejected) && <p role="alert" className="operation-error">
      {failure?.message || operationErrorMessage(rejected && rejected.metadata.result) || 'Worker 拒绝了该回复，请核对最新调查状态。'}
    </p>}
  </form>;
}

export function HumanRequestsPanel({ detail, events, reload }: {
  detail: SessionDetail; events: SessionStreamEvent[]; reload: () => void;
}) {
  const pending = detail.human_requests.some(request => request.status === 'pending');
  return <Panel title="人工请求">
    {pending && <><OperatorAccess /><InvestigatePermission /></>}
    {detail.human_requests.length ? <div className="human-request-list">{detail.human_requests.map(request =>
      <article className="human-request" key={request.request_id}>
        <div className="record-heading"><StatusBadge value={request.status} /><code className="full-id">{request.request_id}</code></div>
        <p className="answer-text">{request.question}</p>
        <div className="human-request-times"><span>创建 {formatTime(request.created_at)}</span><span>到期 {formatTime(request.expires_at)}</span></div>
        {request.status === 'pending' && <AnswerForm request={request} session={detail.session} events={events} reload={reload} />}
        {request.status === 'expired' && <p className="panel-footnote request-footnote">该人工请求已过期。</p>}
      </article>,
    )}</div> : <EmptyState title="暂无人工请求" description="此 Session 暂无需要人工补充的线索。" />}
  </Panel>;
}
