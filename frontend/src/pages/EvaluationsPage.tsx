import { BookOpen, ChartNoAxesCombined, CheckCircle2, ChevronRight, Database, Info, MinusCircle } from 'lucide-react';
import { Link, useParams } from 'react-router-dom';
import type {
  EvaluationDetail, EvaluationList, EvaluationScope, EvaluationSummary, EvaluationTable,
} from '../api/types';
import { DataState, EmptyState, PageHeader, Panel, StatusBadge } from '../components/ui';
import { useApi } from '../hooks/useApi';

const modes = {
  offline_replay: 'Mock 离线回放',
  local_load: '本地 MySQL 压测',
  local_retrieval: '本地检索实测',
};
const icons = { diagnosis: ChartNoAxesCombined, load: Database, retrieval: BookOpen };
const scopes: [keyof EvaluationScope, string][] = [
  ['mock', 'Mock 脚本'], ['real_local_services', '本地服务 / MySQL'],
  ['real_model', '真实模型'], ['human_approval', '人工审批'],
];

function SummaryRow({ item }: { item: EvaluationSummary }) {
  const Icon = icons[item.kind];
  return <li>
    <Link className="eval-row" to={'/evaluations/' + encodeURIComponent(item.evaluation_id)}>
      <div className="eval-summary">
        <span className="eval-icon"><Icon size={20} aria-hidden="true" /></span>
        <div>
          <h3>{item.title} <small>v{item.version}</small></h3>
          <span>{item.sample_count.toLocaleString('zh-CN')} {item.sample_unit} · 数据集 {item.dataset_version}</span>
        </div>
      </div>
      <div className="eval-mode">
        <StatusBadge value={modes[item.execution_mode]} tone={item.execution_mode === 'offline_replay' ? 'amber' : 'blue'} />
        <span>真实模型请求 {item.real_model_requests} 次</span>
      </div>
      <dl className="eval-metrics">
        {item.metrics.map(metric => <div key={metric.label}>
          <dt>{metric.label}</dt><dd>{metric.value}</dd>
        </div>)}
      </dl>
      <ChevronRight className="eval-arrow" size={17} aria-hidden="true" />
    </Link>
  </li>;
}

function Archive() {
  const result = useApi<EvaluationList>('/api/evaluations');
  const items = result.data?.items ?? [];
  return <>
    <PageHeader title="历史评测摘要" description="只读归档。选择一项查看对照结果、样本和验证范围。"
      loading={result.loading} reload={result.reload} fetchedAt={result.fetchedAt} />
    <Panel title="评测记录" action={result.data && <span className="badge gray">{items.length} 份快照</span>}>
      <DataState loading={result.loading} error={result.error} retry={result.reload}>
        {items.length ? <ul className="eval-list">
          {items.map(item => <SummaryRow key={item.evaluation_id} item={item} />)}
        </ul> : <EmptyState title="暂无历史评测" description="当前没有可供查看的归档快照。" />}
      </DataState>
    </Panel>
    <p className="eval-context" role="note"><Info size={16} aria-hidden="true" />
      <span>诊断使用脚本回放，负载与检索在隔离环境实测。阶段 2 的单次 DeepSeek 联调另见验收报告，未计入这些指标。三项均未验证真人审批。</span>
    </p>
  </>;
}

function ResultTable({ table }: { table: EvaluationTable }) {
  return <Panel title={table.title} className="eval-table">
    <div className="table-scroll" role="region" tabIndex={0} aria-label={table.title + '，可横向滚动'}>
      <table aria-label={table.title}>
        <thead><tr>{table.columns.map(column => <th scope="col" key={column}>{column}</th>)}</tr></thead>
        <tbody>{table.rows.map(([label, ...values], index) => <tr key={index}>
          <th scope="row">{label}</th>
          {values.map((value, i) => <td key={i}>{value}</td>)}
        </tr>)}</tbody>
      </table>
    </div>
  </Panel>;
}

function Report({ id }: { id: string }) {
  const result = useApi<EvaluationDetail>('/api/evaluations/' + encodeURIComponent(id));
  const item = result.data;
  return <>
    <PageHeader title={item?.title ?? '评测详情'} back={{ to: '/evaluations', label: '全部评测' }}
      description={item ? `快照 v${item.version} · 数据集 ${item.dataset_version} · ${item.sample_count.toLocaleString('zh-CN')} ${item.sample_unit} · 只读` : '只读归档'}
      loading={result.loading} reload={result.reload} fetchedAt={result.fetchedAt} />
    <DataState loading={result.loading} error={result.error} retry={result.reload}>
      {item && <>
        <section className="eval-scope" aria-label="验证范围">
          <h2>{modes[item.execution_mode]} · 真实模型请求 {item.real_model_requests} 次</h2>
          <p>{item.scope_note}</p>
          <ul>{scopes.map(([key, label]) => {
            const included = item.validation_scope[key];
            const Icon = included ? CheckCircle2 : MinusCircle;
            return <li key={key} className={included ? 'included' : ''}>
              <Icon size={15} aria-hidden="true" />{label} · {included ? '已覆盖' : '未覆盖'}
            </li>;
          })}</ul>
        </section>
        {item.tables.map(table => <ResultTable key={table.title} table={table} />)}
        <div className="eval-notes">
          <Panel title="评价口径"><ul>{item.methodology.map(line => <li key={line}>{line}</li>)}</ul></Panel>
          <Panel title="已知限制"><ul>{item.known_limitations.map(line => <li key={line}>{line}</li>)}</ul></Panel>
        </div>
        <ResultTable table={item.samples} />
        <Panel title="归档来源">
          <dl className="eval-source">
            <div><dt>验收报告</dt><dd>{item.source_report}</dd></div>
            <div><dt>Git 基线</dt><dd>{item.git_sha}</dd></div>
            <div><dt>文件 SHA-256</dt><dd>{item.sha256}</dd></div>
          </dl>
        </Panel>
      </>}
    </DataState>
  </>;
}

export default function EvaluationsPage() {
  const { evaluationId } = useParams();
  return evaluationId ? <Report id={evaluationId} /> : <Archive />;
}
