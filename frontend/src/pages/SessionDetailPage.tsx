import { ArrowRight, ArrowUpRight, BookOpen } from 'lucide-react';
import { useEffect, useRef } from 'react';
import { Link, useParams } from 'react-router-dom';
import type { SessionDetail } from '../api/types';
import { HumanRequestsPanel } from '../components/InvestigationActions';
import { InvestigationText } from '../components/InvestigationText';
import { useOperator } from '../components/OperatorAccess';
import { SessionTimeline } from '../components/SessionTimeline';
import { DataState, EmptyState, Fields, OriginValue, PageHeader, Panel, ResultTrustCallout, StatusBadge, TechnicalValue, originLabels } from '../components/ui';
import { useApi } from '../hooks/useApi';
import { useSessionEvents } from '../hooks/useSessionEvents';
import { formatTime, recordPath } from '../lib/format';
import { knowledgeVersionPath } from '../lib/knowledge';

function BudgetBar({ label, used, limit }: { label: string; used: number; limit: number | null }) {
  const knownPositive = limit !== null && limit > 0;
  const percent = knownPositive ? Math.min(100, used / limit * 100) : 0;
  return <div className="budget-item">
    <div><span>{label}</span><strong>{used}<span> / {limit ?? '未记录'}</span></strong></div>
    <div className="budget-track" role={knownPositive ? 'progressbar' : undefined}
      aria-label={label} aria-valuemin={knownPositive ? 0 : undefined}
      aria-valuemax={knownPositive ? limit : undefined} aria-valuenow={knownPositive ? Math.min(used, limit) : undefined}
      aria-valuetext={used + ' / ' + (limit ?? '未记录')}>
      <span className={knownPositive && used >= limit ? 'at-limit' : ''} style={{ width: percent + '%' }} />
    </div>
    {limit === 0 && <small>此额度未开放</small>}
  </div>;
}

export function SessionDetailPage() {
  const { sessionId = '' } = useParams();
  return <SessionWorkbench key={sessionId} sessionId={sessionId} />;
}

function SessionWorkbench({ sessionId }: { sessionId: string }) {
  const result = useApi<SessionDetail>('/api/sessions/' + encodeURIComponent(sessionId), true);
  const detail = result.data;
  const { token } = useOperator();
  const timeline = useSessionEvents(sessionId, token, detail !== null);
  const refreshed = useRef(0);
  const { loading, reload } = result;
  useEffect(() => {
    if (!loading && timeline.snapshotRevision > refreshed.current) {
      refreshed.current = timeline.snapshotRevision;
      reload();
    }
  }, [loading, reload, timeline.snapshotRevision]);
  const checkpointLimits = detail?.limits_source === 'session_checkpoint' ? detail.limits : null;
  return <>
    <PageHeader title="Session 详情" description="调查结论、可信度审查、证据来源、资源用量与后续处理进度。"
      back={{ to: '/sessions', label: '返回 Sessions' }} loading={result.loading}
      reload={result.reload} fetchedAt={result.fetchedAt} />
    {detail && result.error && <p role="alert" className="operation-error snapshot-error">详情更新失败，当前显示上次读取的数据。{result.error}</p>}
    <DataState loading={result.loading && !detail} error={detail ? null : result.error} retry={result.reload}>
      {detail && <>
        <div className="detail-banner">
          <div><span className="eyebrow">INVESTIGATION SESSION</span><h2>{detail.session.service}</h2><span className="full-id">{detail.session.session_id}</span></div>
          <div className="session-summary">
            <div className="badge-group"><span className="status-caption">执行状态</span><StatusBadge value={detail.session.status} /></div>
            <div className="session-metrics"><span><strong>{detail.session.total_model_requests}</strong> 模型调用</span><span><strong>{detail.session.total_tool_executions}</strong> 工具执行</span></div>
          </div>
        </div>
        <div className="detail-layout">
          <div className="detail-main">
            <HumanRequestsPanel detail={detail} events={timeline.events} reload={reload} />
            <Panel title="Incident 累计预算" subtitle="同一授权组共享额度，包含相关 Session 的已用次数">
              <div className="budget-grid">
                <BudgetBar label="尝试次数" used={detail.incident_budget_usage.attempts} limit={checkpointLimits?.max_attempts ?? null} />
                <BudgetBar label="模型请求" used={detail.incident_budget_usage.model_requests} limit={checkpointLimits?.max_model_requests ?? null} />
                <BudgetBar label="工具执行" used={detail.incident_budget_usage.tool_executions} limit={checkpointLimits?.max_tool_executions ?? null} />
                <BudgetBar label="恢复次数" used={detail.incident_budget_usage.resumes} limit={checkpointLimits?.max_resumes ?? null} />
                <BudgetBar label="人类提问" used={detail.incident_budget_usage.human_requests} limit={checkpointLimits?.max_human_requests ?? null} />
              </div>
              <p className="panel-footnote">授权开始：{formatTime(detail.incident_budget_usage.started_at)} · 时长上限：{checkpointLimits ? `${checkpointLimits.max_duration_seconds} 秒` : '未记录'}</p>
              <p className="panel-footnote">{checkpointLimits ? '上限来自此调查持久化的执行配置。' : '历史调查未保存执行上限，无法确认当时约束。'}</p>
            </Panel>
            <Panel title="Agent 最终回答" subtitle="调查结论、语义可信状态与服务恢复验证分别记录"
              action={detail.investigation_result && <StatusBadge value={detail.investigation_result.status} />}>
              {detail.investigation_result ? <div className="answer-container">
                <ResultTrustCallout trust={detail.investigation_result.result_trust}
                  originStatus={detail.investigation_result.origin_status}
                  evidenceOrigin={detail.investigation_result.evidence_origin}
                  originNote={detail.investigation_result.origin_note} />
                <InvestigationText text={detail.investigation_result.answer || '没有保存回答正文。'} />
                <div className="answer-meta">模型轮次 {detail.investigation_result.model_rounds} · 工具调用 {detail.investigation_result.tool_calls}
                  {detail.investigation_result.answer_truncated && <span className="truncated"> · 回答已被 API 截断为 8000 字符</span>}
                </div>
              </div> : <EmptyState title="尚无最终回答" description="当前 Session 没有保存最终调查结果；请结合运行状态查看。" />}
            </Panel>
            {detail.runbook_citations && detail.runbook_citations.length > 0 && (
              <Panel
                title="手册引用（辅助线索，非实时状态）"
                subtitle="调查过程中通过 search_runbooks 检索到的已发布 Runbook 切片；仅作排查参考，不代表实时系统状态或已确认根因"
              >
                <ul className="kb-citations-list" aria-label="手册引用列表">
                  {detail.runbook_citations.map((citation, index) => (
                    <li
                      className="kb-citation-item"
                      key={`${citation.document_id}-${citation.version_id}-${citation.chunk_id}-${index}`}
                    >
                      <div className="kb-citation-head">
                        <span className="kb-citation-title">
                          <BookOpen size={14} aria-hidden="true" style={{ verticalAlign: '-2px', marginRight: '6px' }} />
                          {citation.title}
                        </span>
                        <Link
                          className="text-link"
                          to={knowledgeVersionPath(citation.document_id, citation.version_id, {
                            start: citation.start_line,
                            end: citation.end_line,
                            chunk: citation.chunk_id,
                          })}
                        >
                          查看手册原文（L{citation.start_line}-L{citation.end_line}）
                          <ArrowUpRight size={14} aria-hidden="true" />
                        </Link>
                      </div>
                      <div className="kb-citation-meta">
                        <span>章节：{citation.heading_path}</span>
                        <span>引用：<code>{citation.citation}</code></span>
                        {citation.score !== null && <span>相关度：{citation.score.toFixed(4)}</span>}
                      </div>
                      {citation.snippet && <p className="kb-citation-snippet">{citation.snippet}</p>}
                    </li>
                  ))}
                </ul>
              </Panel>
            )}
          </div>
          <aside className="detail-aside" aria-label="Session 调查信息和后续处理">
            <SessionTimeline events={timeline.events} connection={timeline.connection} reconnect={timeline.reconnect} />
            <Panel title="调查信息" action={<Link className="text-link" to={recordPath('incidents', detail.session.incident_id)}>关联 Incident<ArrowRight size={14} /></Link>}>
              <Fields items={[
                ['数据来源', detail.investigation_result ? originLabels[detail.origin_status] : <OriginValue status={detail.origin_status} evidenceOrigin={detail.evidence_origin} note={detail.origin_note} />],
                ['来源标识', <TechnicalValue value={detail.evidence_origin} />],
                ['创建时间', formatTime(detail.session.created_at)], ['更新时间', formatTime(detail.session.updated_at)],
                ['结束时间', formatTime(detail.session.completed_at)], ['下次重试', formatTime(detail.session.next_retry_at)],
                ['当前尝试模型轮次', detail.session.current_attempt_rounds], ['当前尝试工具调用', detail.session.current_attempt_tool_calls],
                ['尝试次数', detail.session.attempt_count], ['最近错误类别', <TechnicalValue value={detail.session.last_error_category} />],
              ]} />
            </Panel>
            <Panel title="结果投影" subtitle="调查结果写入 Incident 的进度">
              <div className={'state-callout ' + (detail.projection.blocked ? 'state-danger' : detail.projection.projected ? 'state-success' : 'state-neutral')}>
                <span className="state-dot" aria-hidden="true" /><strong>{detail.projection.blocked ? '投影已阻塞' : detail.projection.projected ? '已写入 Incident' : '尚未写入 Incident'}</strong>
              </div>
              <Fields items={[
                ['错误类别', <TechnicalValue value={detail.projection.error_category} />], ['重试时间', formatTime(detail.projection.retry_at)],
              ]} />
            </Panel>
            <Panel title="提案生成" subtitle="Remediation 生成任务状态">
              <div className="proposal-status"><StatusBadge value={detail.proposal_generation.status} /></div>
              <Fields items={[
                ['生成尝试', detail.proposal_generation.attempts], ['阻塞原因', <TechnicalValue value={detail.proposal_generation.blocked_reason} />],
                ['错误类别', <TechnicalValue value={detail.proposal_generation.error_category} />], ['证据缺口', <TechnicalValue value={detail.proposal_generation.evidence_gap} />],
                ['重试时间', formatTime(detail.proposal_generation.retry_at)],
              ]} />
              <p className="panel-footnote">此状态仅表示生成任务进度，不代表已生成或获批修复提案。</p>
            </Panel>
          </aside>
        </div>
      </>}
    </DataState>
  </>;
}
