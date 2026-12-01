import { useMemo } from 'react';
import { Link } from 'react-router-dom';
import { operationErrorMessage } from '../api/client';
import type { StreamConnection } from '../api/sessionEvents';
import type { RunbookCitationView, SessionStreamEvent } from '../api/types';
import { formatTime } from '../lib/format';
import { knowledgeVersionPath } from '../lib/knowledge';
import { EmptyState, Panel, StatusBadge } from './ui';

const connectionLabels = {
  connecting: '正在连接',
  connected: '实时连接已接通',
  reconnecting: '正在重连',
  stopped: '实时连接已停止',
};

function firstOccurrences<T>(items: T[], seen: Set<string>, keyOf: (item: T) => string) {
  return items.filter(item => {
    const key = keyOf(item);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function citationKey(citation: RunbookCitationView) {
  return `${citation.document_id}/${citation.version_id}/${citation.chunk_id}`;
}

export function SessionTimeline({ events, connection, reconnect }: {
  events: SessionStreamEvent[]; connection: StreamConnection; reconnect: () => void;
}) {
  const ordered = useMemo(() => {
    const observations = new Set<string>();
    const citations = new Set<string>();
    return [...events].sort((a, b) => a.sequence - b.sequence).map(event => ({
      event,
      tools: firstOccurrences(event.tool_summaries, observations, tool => tool.observation_id),
      runbooks: firstOccurrences(event.runbook_citations, citations, citationKey),
    })).reverse();
  }, [events]);
  return <Panel title="实时事件">
    <div className="stream-state">
      <p role="status" className={`stream-connection ${connection.phase}`}>
        <span aria-hidden="true" />{connectionLabels[connection.phase]}
        {connection.message && <small>{connection.message}</small>}
      </p>
      {connection.phase === 'stopped' && <button className="button" onClick={reconnect}>重新连接</button>}
    </div>
    {ordered.length ? <ol className="session-timeline" aria-label="调查事件时间线" tabIndex={0}>
      {ordered.map(({ event, tools, runbooks }) => {
        const { previous_status: previous, status, result, request_id: requestId } = event.metadata;
        const pendingRequest = event.event_type === 'human_request_created'
          && event.pending_human_requests.find(request => request.request_id === requestId);
        return <li className="session-event" key={event.event_id} data-event-id={event.event_id}>
          <strong>{event.summary}</strong>
          <div className="session-event-meta">
            <time dateTime={event.timestamp}>{formatTime(event.timestamp)}</time><span>{event.actor}</span>
          </div>
          {event.event_type === 'session_status_changed' && typeof previous === 'string' && typeof status === 'string'
            && <div className="badge-group"><StatusBadge value={previous} /><span aria-label="变为">→</span><StatusBadge value={status} /></div>}
          {event.event_type === 'command_processed' && status === 'rejected'
            && <p className="operation-error">{operationErrorMessage(result) || '人工命令未通过状态校验。'}</p>}
          {pendingRequest && <p>{pendingRequest.question}</p>}
          {tools.length > 0 && <ul className="timeline-evidence" aria-label="工具摘要">
            {tools.map(tool => <li key={tool.observation_id}>
              <code>{tool.tool_name}</code> <StatusBadge value={tool.status} />
              <p>{tool.summary}</p>
            </li>)}
          </ul>}
          {runbooks.length > 0 && <ul className="timeline-evidence" aria-label="手册引用">
            {runbooks.map(citation => <li key={citationKey(citation)}>
              <Link className="text-link" to={knowledgeVersionPath(citation.document_id, citation.version_id, {
                start: citation.start_line, end: citation.end_line, chunk: citation.chunk_id,
              })}>{citation.title}（L{citation.start_line}–L{citation.end_line}）</Link>
            </li>)}
          </ul>}
        </li>;
      })}
    </ol> : <EmptyState title="暂无调查事件" description="事件保存后会出现在这里。" />}
  </Panel>;
}
