import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { expect, it, vi } from 'vitest';
import { App } from '../src/App';
import type { EvaluationDetail, EvaluationSummary } from '../src/api/types';
import { json } from './fixtures';

const diagnosis: EvaluationSummary = {
  evaluation_id: 'm4_1_v1', kind: 'diagnosis', title: '诊断对照评测', version: 1,
  dataset_version: 'm4.1-v1', sample_count: 8, sample_unit: '个案例 × 2 组',
  execution_mode: 'offline_replay', real_model_requests: 0, git_sha: 'a'.repeat(40),
  sha256: 'b'.repeat(64), metrics: [{ label: '根因命中', value: '5/5' }],
  verified_scopes: ['mock', 'real_local_services'],
};
const load: EvaluationSummary = {
  ...diagnosis, evaluation_id: 'm4_2_load_v1', title: '共享 MySQL 并发负载',
  kind: 'load', execution_mode: 'local_load', sample_count: 4868, sample_unit: '条操作观测',
  metrics: [{ label: '死锁 · After', value: '0 / 0 / 0' }],
};
const retrieval: EvaluationSummary = {
  ...diagnosis, evaluation_id: 'stage2_retrieval_v1', title: 'Runbook 检索对照',
  kind: 'retrieval', execution_mode: 'local_retrieval', sample_count: 30, sample_unit: '条标注查询',
  metrics: [{ label: 'Recall@5', value: '1.000' }], verified_scopes: ['real_local_services'],
};

function details(item: EvaluationSummary): EvaluationDetail {
  return {
    ...item,
    validation_scope: {
      mock: item.kind !== 'retrieval', real_local_services: true, real_model: false, human_approval: false,
    },
    scope_note: '未测模型推理能力。',
    tables: [{ title: '指标对照', columns: ['组别', '有效引用'], rows: [['no_rag', '不适用（0/0）'], ['with_rag', '6/6']] }],
    samples: { title: '关联样本', columns: ['案例', '轮次'], rows: [['case-one', 3]] },
    methodology: ['引用按声明核对。'], known_limitations: ['只测单机。'], source_report: 'report.md',
  };
}

function open(path = '/evaluations') {
  render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
}

it('navigates the archive and read-only report without issuing any writes', async () => {
  const fetchMock = vi.fn(async (url: string, _options: RequestInit) => new URL(url).pathname === '/api/evaluations'
    ? json({ items: [diagnosis, load, retrieval] }) : json(details(diagnosis)));
  vi.stubGlobal('fetch', fetchMock);
  open();
  expect(await screen.findByRole('link', { name: '评测摘要' })).toHaveAttribute('aria-current', 'page');
  expect(await screen.findByText('Mock 离线回放')).toBeVisible();
  expect(screen.getByText('本地 MySQL 压测')).toBeVisible();
  expect(screen.getByText('本地检索实测')).toBeVisible();
  expect(screen.getByText('8 个案例 × 2 组', { exact: false })).toBeVisible();
  expect(screen.getByText('0 / 0 / 0')).toBeVisible();
  expect(screen.getByText(/单次 DeepSeek 联调/)).toBeVisible();
  fireEvent.click(screen.getByRole('link', { name: /诊断对照评测/ }));
  const table = await screen.findByRole('table', { name: '指标对照' });
  expect(within(table).getByText('不适用（0/0）')).toBeVisible();
  expect(within(table).getByText('6/6')).toBeVisible();
  expect(screen.getByText('只读模式')).toBeVisible();
  expect(screen.getByText('Mock 脚本 · 已覆盖')).toBeVisible();
  expect(screen.getByText('本地服务 / MySQL · 已覆盖')).toBeVisible();
  expect(screen.getByText('真实模型 · 未覆盖')).toBeVisible();
  expect(screen.getByText('人工审批 · 未覆盖')).toBeVisible();
  expect(screen.getByText('case-one')).toBeVisible();
  expect(screen.getByText('只测单机。')).toBeVisible();
  expect(screen.getByText('引用按声明核对。')).toBeVisible();
  expect(screen.getByRole('link', { name: '全部评测' })).toHaveAttribute('href', '/evaluations');
  expect(fetchMock.mock.calls.map(([url, options]) => [new URL(url).pathname, options.method])).toEqual([
    ['/api/evaluations', 'GET'], ['/api/evaluations/m4_1_v1', 'GET'],
  ]);
});

it('distinguishes local retrieval from scripted model replay', async () => {
  vi.stubGlobal('fetch', async () => json(details(retrieval)));
  open('/evaluations/stage2_retrieval_v1');
  expect(await screen.findByText('Mock 脚本 · 未覆盖')).toBeVisible();
  expect(screen.getByText('本地检索实测 · 真实模型请求 0 次')).toBeVisible();
});

it('keeps an empty response distinct from an invalid archive and allows retry', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(json({ detail: 'evaluation_snapshot_invalid' }, 503))
    .mockResolvedValueOnce(json({ items: [] })));
  open();
  expect(await screen.findByRole('alert')).toHaveTextContent('完整性校验失败');
  fireEvent.click(screen.getByRole('button', { name: '重新加载' }));
  expect(await screen.findByText('暂无历史评测')).toBeVisible();
});

it('renders a controlled not-found state for a missing detail', async () => {
  vi.stubGlobal('fetch', async () => json({ detail: 'evaluation_not_found' }, 404));
  open('/evaluations/missing');
  expect(await screen.findByRole('alert')).toHaveTextContent('未找到评测快照');
  expect(screen.queryByRole('table')).toBeNull();
});
