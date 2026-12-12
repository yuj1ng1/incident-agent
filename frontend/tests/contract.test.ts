// @vitest-environment node
import { mkdtempSync, readFileSync, rmdirSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { expect, it } from 'vitest';

interface Schema {
  $ref?: string;
  type?: string;
  const?: string | boolean;
  enum?: (string | boolean)[];
  anyOf?: Schema[];
  properties?: Record<string, Schema>;
  required?: string[];
  items?: Schema;
  default?: unknown;
  additionalProperties?: boolean | Schema;
}
const contract = JSON.parse(readFileSync(new URL('./api-contract.json', import.meta.url), 'utf8')) as {
  responses: Record<string, Schema>;
  writes: Record<string, { method: string; status: number; request: Schema; response: Schema }>;
  schemas: Record<string, Schema>;
  serialization: Record<string, { exclude_unset: boolean; exclude_defaults: boolean; exclude_none: boolean }>;
};

function schemaType(schema: Schema, input = false): string {
  if (schema.$ref) return (input ? 'Input_' : 'Schema_') + schema.$ref.split('/').at(-1);
  if (schema.anyOf) return '(' + schema.anyOf.map(type => schemaType(type, input)).join(' | ') + ')';
  if ('const' in schema) return JSON.stringify(schema.const);
  if (schema.enum) return schema.enum.map(value => JSON.stringify(value)).join(' | ');
  if (schema.type === 'array') return 'Array<' + schemaType(schema.items!, input) + '>';
  if (schema.type === 'object' && typeof schema.additionalProperties === 'object') return 'Record<string, ' + schemaType(schema.additionalProperties, input) + '>';
  if (schema.type === 'object') return '{ ' + Object.entries(schema.properties || {}).map(([name, field]) => {
    // These responses include defaults. The Python test verifies live response
    // serialization flags, so a default cannot silently become an absent field.
    const optional = !schema.required?.includes(name) && (input || !('default' in field));
    return JSON.stringify(name) + (optional ? '?' : '') + ': ' + schemaType(field, input);
  }).join('; ') + ' }';
  if (schema.type === 'integer' || schema.type === 'number') return 'number';
  if (['string', 'boolean', 'null'].includes(schema.type || '')) return schema.type!;
  throw new Error('Unsupported OpenAPI field: ' + JSON.stringify(schema));
}

it('checks actual TypeScript response types against live-checked OpenAPI, including nested fields, enums, optionality and nullability', () => {
  for (const flags of Object.values(contract.serialization)) {
    expect(flags).toEqual({ exclude_unset: false, exclude_defaults: false, exclude_none: false });
  }
  const typePath = fileURLToPath(new URL('../src/api/types.ts', import.meta.url)).replaceAll('\\', '/');
  const assertions = [
    ['IncidentPage', '/api/incidents'], ['IncidentDetail', '/api/incidents/{incident_id}'],
    ['IncidentSignals', '/api/incidents/{incident_id}/signals'],
    ['SessionPage', '/api/sessions'], ['SessionDetail', '/api/sessions/{session_id}'],
    ['RemediationPage', '/api/remediations'], ['RemediationDetail', '/api/remediations/{proposal_id}'],
    ['OperatorView', '/api/operator'],
    ['KnowledgeDocumentPage', '/api/knowledge/documents'],
    ['KnowledgeVersionDetail', '/api/knowledge/documents/{document_id}/versions/{version_id}'],
    ['KnowledgeSearchResponse', '/api/knowledge/search'],
    ['EvaluationList', '/api/evaluations'],
    ['EvaluationDetail', '/api/evaluations/{evaluation_id}'],
  ].map(([name, path]) => 'type Check_' + name + ' = Assert<Equal<' + name + ', ' + schemaType(contract.responses[path]) + '>>;');
  const writeAssertions = [
    ['/api/incidents/{incident_id}/investigations', 'StartInvestigationRequest', 'InvestigationStartReceipt', 201],
    ['/api/sessions/{session_id}/human-requests/{request_id}/answer', 'AnswerHumanRequest', 'HumanAnswerReceipt', 202],
  ] as const;
  for (const [path, request, response, status] of writeAssertions) {
    const actual = contract.writes[path];
    expect(actual.method).toBe('POST');
    expect(actual.status).toBe(status);
    assertions.push(`type Check_${request} = Assert<Equal<${request}, ${schemaType(actual.request, true)}>>;`);
    assertions.push(`type Check_${response} = Assert<Equal<${response}, ${schemaType(actual.response)}>>;`);
  }
  // Flatten intersections in retained investigation records without widening
  // literal unions or dropping optional/nullable fields.
  const source = [
    'import type { IncidentPage, IncidentDetail, IncidentSignals, IncidentSummary, SessionPage, SessionDetail, SessionSummary, SessionStatus, RemediationPage, RemediationDetail, OperatorView, KnowledgeDocumentPage, KnowledgeVersionDetail, KnowledgeSearchResponse, EvaluationList, EvaluationDetail, StartInvestigationRequest, InvestigationStartReceipt, AnswerHumanRequest, HumanAnswerReceipt } from ' + JSON.stringify(typePath) + ';',
    'type Normalize<T> = T extends readonly unknown[] ? { [K in keyof T]: Normalize<T[K]> } : T extends object ? { [K in keyof T]: Normalize<T[K]> } : T;',
    'type Equal<A, B> = (<T>() => T extends Normalize<A> ? 1 : 2) extends (<T>() => T extends Normalize<B> ? 1 : 2) ? true : false;',
    'type Assert<T extends true> = T;',
    ...Object.entries(contract.schemas).map(([name, schema]) => 'type Schema_' + name + ' = ' + schemaType(schema) + ';'),
    ...Object.entries(contract.schemas).map(([name, schema]) => 'type Input_' + name + ' = ' + schemaType(schema, true) + ';'),
    ...assertions,
    'type Check_Status = Assert<Equal<SessionStatus, Schema_SessionStatus>>;',
    // Negative probes ensure the equality check rejects common drift cases.
    'type Reject_Missing = Assert<Equal<Omit<IncidentSummary, "service">, IncidentSummary> extends false ? true : false>;',
    'type Reject_Optional = Assert<Equal<Omit<IncidentSummary, "service"> & { service?: string }, IncidentSummary> extends false ? true : false>;',
    'type Reject_Null = Assert<Equal<Omit<SessionSummary, "last_error_category"> & { last_error_category: string }, SessionSummary> extends false ? true : false>;',
    'type Reject_Enum = Assert<Equal<Omit<SessionSummary, "status"> & { status: string }, SessionSummary> extends false ? true : false>;',
    'type Reject_Nested = Assert<Equal<Omit<SessionDetail, "limits"> & { limits: SessionDetail["limits"] & { drifted?: number } }, SessionDetail> extends false ? true : false>;',
    'type Reject_KnowledgeStatus = Assert<Equal<Omit<KnowledgeSearchResponse, "status"> & { status: string }, KnowledgeSearchResponse> extends false ? true : false>;',
    'type Reject_EvaluationMode = Assert<Equal<EvaluationList["items"][number]["execution_mode"], string> extends false ? true : false>;',
    'type Reject_EvaluationScope = Assert<Equal<Omit<EvaluationDetail["validation_scope"], "human_approval">, EvaluationDetail["validation_scope"]> extends false ? true : false>;',
    'type Reject_EvaluationCell = Assert<Equal<EvaluationDetail["samples"]["rows"], string[][]> extends false ? true : false>;',
  ].join('\n');
  // Compile temporary assertions with the project's installed compiler. No
  // compiler API dependency, checked-in generated TS, or Python in npm test.
  const directory = mkdtempSync(join(tmpdir(), 'incident-contract-'));
  const sourcePath = join(directory, 'contract.ts');
  const configPath = join(directory, 'tsconfig.json');
  try {
    writeFileSync(sourcePath, source);
    writeFileSync(configPath, JSON.stringify({ compilerOptions: {
      strict: true, noEmit: true, skipLibCheck: true, target: 'ES2022',
      module: 'ESNext', moduleResolution: 'Bundler', types: [],
    }, files: [sourcePath] }));
    const compiler = fileURLToPath(new URL('../node_modules/typescript/bin/tsc', import.meta.url));
    const result = spawnSync(process.execPath, [compiler, '--project', configPath], { encoding: 'utf8', timeout: 30000 });
    expect(result.error).toBeUndefined();
    expect(result.status, result.stdout + result.stderr).toBe(0);
  } finally {
    // Remove only the exact files created by this test.
    for (const path of [sourcePath, configPath]) {
      try { unlinkSync(path); } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
    }
    rmdirSync(directory);
  }
}, 35000);

it('checks TypeScript SSE event types against sse-contract.json, including negative probes', () => {
  const sseContract = JSON.parse(readFileSync(new URL('./sse-contract.json', import.meta.url), 'utf8')) as {
    endpoints: Record<string, { media_type: string; resume_header: string; events: Record<string, Schema> }>;
    schemas: Record<string, Schema>;
  };
  const endpoint = sseContract.endpoints['/api/sessions/{session_id}/events'];
  expect(endpoint.media_type).toBe('text/event-stream');
  expect(endpoint.resume_header).toBe('Last-Event-ID');
  const typePath = fileURLToPath(new URL('../src/api/types.ts', import.meta.url)).replaceAll('\\', '/');
  const assertions = [
    ['SessionStreamEvent', endpoint.events.session_event],
    ['SessionStreamHeartbeat', endpoint.events.heartbeat],
    ['SessionStreamError', endpoint.events.stream_error],
  ] as const;
  const checks = assertions.map(([name, schema]) =>
    'type Check_' + name + ' = Assert<Equal<' + name + ', ' + schemaType(schema) + '>>;',
  );
  const source = [
    'import type { SessionStreamEvent, SessionStreamHeartbeat, SessionStreamError } from ' + JSON.stringify(typePath) + ';',
    'type Normalize<T> = T extends readonly unknown[] ? { [K in keyof T]: Normalize<T[K]> } : T extends object ? { [K in keyof T]: Normalize<T[K]> } : T;',
    'type Equal<A, B> = (<T>() => T extends Normalize<A> ? 1 : 2) extends (<T>() => T extends Normalize<B> ? 1 : 2) ? true : false;',
    'type Assert<T extends true> = T;',
    ...Object.entries(sseContract.schemas).map(([name, schema]) => 'type Schema_' + name + ' = ' + schemaType(schema) + ';'),
    ...checks,
    'type Reject_StreamMissingCursor = Assert<Equal<Omit<SessionStreamEvent, "cursor">, SessionStreamEvent> extends false ? true : false>;',
    'type Reject_StreamErrorDetail = Assert<Equal<Omit<SessionStreamError, "detail"> & { detail: string }, SessionStreamError> extends false ? true : false>;',
  ].join('\n');
  const directory = mkdtempSync(join(tmpdir(), 'incident-sse-contract-'));
  const sourcePath = join(directory, 'contract.ts');
  const configPath = join(directory, 'tsconfig.json');
  try {
    writeFileSync(sourcePath, source);
    writeFileSync(configPath, JSON.stringify({ compilerOptions: {
      strict: true, noEmit: true, skipLibCheck: true, target: 'ES2022',
      module: 'ESNext', moduleResolution: 'Bundler', types: [],
    }, files: [sourcePath] }));
    const compiler = fileURLToPath(new URL('../node_modules/typescript/bin/tsc', import.meta.url));
    const result = spawnSync(process.execPath, [compiler, '--project', configPath], { encoding: 'utf8', timeout: 30000 });
    expect(result.error).toBeUndefined();
    expect(result.status, result.stdout + result.stderr).toBe(0);
  } finally {
    for (const path of [sourcePath, configPath]) {
      try { unlinkSync(path); } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
    }
    rmdirSync(directory);
  }
}, 35000);
