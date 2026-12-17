import { Fragment, useCallback, useEffect, useState } from 'react';
import {
  getAudit,
  getDocuments,
  getMetrics,
  getRuntimeConfig,
  ingestDocument,
  reindexDocuments,
  runEvaluation,
  verifyAudit,
} from '../lib/api';
import type { AuditRecord, DashboardMetrics, DocumentRecord, RuntimeConfig } from '../types';

type Tab = 'overview' | 'documents' | 'audit' | 'config';

function formatNumber(value: number | undefined, digits = 0): string {
  if (value === undefined || Number.isNaN(value)) return '–';
  return value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function formatTime(epochMs: number | undefined): string {
  if (!epochMs) return '–';
  return new Date(epochMs).toLocaleString();
}

function currentMetrics(metrics: DashboardMetrics | null) {
  return metrics?.performance.metrics ?? {};
}

function ScoreBar({ label, value, max = 10 }: { label: string; value: number; max?: number }) {
  const percent = Math.max(0, Math.min(100, (value / max) * 100));
  const tone = percent >= 80 ? 'good' : percent >= 60 ? 'ok' : 'bad';
  return (
    <div className="score-row">
      <span>{label}</span>
      <div className="score-track">
        <div className={`score-fill ${tone}`} style={{ width: `${percent}%` }} />
      </div>
      <strong>{value ? value.toFixed(2) : '–'}</strong>
    </div>
  );
}

export default function Admin() {
  const [tab, setTab] = useState<Tab>('overview');
  const [metrics, setMetrics] = useState<DashboardMetrics | null>(null);
  const [documents, setDocuments] = useState<DocumentRecord[]>([]);
  const [audit, setAudit] = useState<AuditRecord[]>([]);
  const [runtime, setRuntime] = useState<RuntimeConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [ingestKey, setIngestKey] = useState('');
  const [ledgerCheck, setLedgerCheck] = useState<{ valid: boolean; count: number; broken_at?: number } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [metricsResult, documentsResult, auditResult, runtimeResult] = await Promise.allSettled([
        getMetrics(24, 7),
        getDocuments(100),
        getAudit(50),
        getRuntimeConfig(),
      ]);
      if (metricsResult.status === 'fulfilled') setMetrics(metricsResult.value);
      else setError(metricsResult.reason?.message ?? 'Could not load metrics.');
      if (documentsResult.status === 'fulfilled') setDocuments(documentsResult.value.items ?? []);
      if (auditResult.status === 'fulfilled') setAudit(auditResult.value.items ?? []);
      if (runtimeResult.status === 'fulfilled') setRuntime(runtimeResult.value);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function handleIngest(event: React.FormEvent) {
    event.preventDefault();
    const key = ingestKey.trim();
    if (!key) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = await ingestDocument({ key });
      setNotice(`Ingested ${key}: ${(result as { chunk_count?: number }).chunk_count ?? '?'} chunks.`);
      setIngestKey('');
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ingestion failed.');
    } finally {
      setBusy(false);
    }
  }

  async function handleReindex() {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = (await reindexDocuments(100)) as { succeeded?: number; failed?: number };
      setNotice(`Reindexed ${result.succeeded ?? 0} document(s), ${result.failed ?? 0} failed.`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Reindex failed.');
    } finally {
      setBusy(false);
    }
  }

  async function handleEvaluate() {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = (await runEvaluation({ action: 'pending', limit: 5 })) as { evaluated?: number; average_overall?: number };
      setNotice(`Evaluated ${result.evaluated ?? 0} answer(s). Mean overall score ${result.average_overall ?? 0}.`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Evaluation failed.');
    } finally {
      setBusy(false);
    }
  }

  async function handleVerify() {
    setBusy(true);
    setError('');
    try {
      setLedgerCheck(await verifyAudit());
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Audit verification failed.');
    } finally {
      setBusy(false);
    }
  }

  const m = currentMetrics(metrics);
  const quality = metrics && !('error' in metrics.quality) ? metrics.quality : null;
  const feedback = metrics && !('error' in metrics.feedback) ? metrics.feedback : null;
  const corpus = metrics?.corpus ?? {};
  const blockRate = m['Queries'] ? ((m['Blocked'] ?? 0) / m['Queries']) * 100 : 0;

  return (
    <div className="admin-page">
      <div className="admin-header">
        <div>
          <h2>Governance dashboard</h2>
          <p className="muted small">
            Last {metrics?.window_hours ?? 24}h of traffic, {metrics?.window_days ?? 7}d of quality and feedback.
          </p>
        </div>
        <button type="button" className="ghost-button" onClick={() => void load()} disabled={loading}>
          {loading ? 'Refreshing...' : 'Refresh'}
        </button>
      </div>

      <nav className="tabs">
        {(['overview', 'documents', 'audit', 'config'] as Tab[]).map((name) => (
          <button
            key={name}
            type="button"
            className={tab === name ? 'tab active' : 'tab'}
            onClick={() => setTab(name)}
          >
            {name === 'overview' ? 'Overview' : name === 'documents' ? 'Documents' : name === 'audit' ? 'Audit trail' : 'Configuration'}
          </button>
        ))}
      </nav>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-info">{notice}</div>}

      {tab === 'overview' && (
        <>
          <section className="kpi-grid">
            <div className="card kpi">
              <span className="kpi-label">Queries</span>
              <strong>{formatNumber(m['Queries'])}</strong>
              <span className="muted small">{formatNumber(corpus.documents)} documents · {formatNumber(corpus.chunks)} chunks</span>
            </div>
            <div className="card kpi">
              <span className="kpi-label">Estimated spend</span>
              <strong>${formatNumber(m['Cost USD'], 2)}</strong>
              <span className="muted small">{formatNumber(m['Input tokens'])} in / {formatNumber(m['Output tokens'])} out</span>
            </div>
            <div className="card kpi">
              <span className="kpi-label">p95 latency</span>
              <strong>{formatNumber(m['Latency p95 ms'])} ms</strong>
              <span className="muted small">retrieval avg {formatNumber(m['Retrieval avg ms'])} ms</span>
            </div>
            <div className="card kpi">
              <span className="kpi-label">Cache hit rate</span>
              <strong>{m['Queries'] ? `${((m['Cache hits'] ?? 0) / m['Queries'] * 100).toFixed(0)}%` : '–'}</strong>
              <span className="muted small">{formatNumber(m['Cache hits'])} served from cache</span>
            </div>
            <div className="card kpi">
              <span className="kpi-label">Guardrail blocks</span>
              <strong>{formatNumber(m['Blocked'])}</strong>
              <span className="muted small">{blockRate.toFixed(1)}% of requests</span>
            </div>
            <div className="card kpi">
              <span className="kpi-label">Model fallbacks</span>
              <strong>{formatNumber(m['Fallbacks'])}</strong>
              <span className="muted small">routing chain resilience</span>
            </div>
          </section>

          <div className="split">
            <section className="card">
              <h3>Answer quality (LLM judge)</h3>
              {quality && quality.scored_count > 0 ? (
                <>
                  <ScoreBar label="Overall" value={quality.average_overall} />
                  <ScoreBar label="Faithfulness" value={quality.average_faithfulness} />
                  <ScoreBar label="Relevance" value={quality.average_relevance} />
                  <ScoreBar label="Completeness" value={quality.average_completeness} />
                  <ScoreBar label="Citation support" value={quality.average_citation_support} />
                  <p className="muted small">
                    {quality.scored_count} scored, {quality.below_threshold} below 7.0
                  </p>
                </>
              ) : (
                <p className="muted">No evaluated answers in this window.</p>
              )}
              <button type="button" className="ghost-button" onClick={() => void handleEvaluate()} disabled={busy}>
                Evaluate 5 pending answers
              </button>
            </section>

            <section className="card">
              <h3>User feedback</h3>
              {feedback && feedback.count > 0 ? (
                <>
                  <ScoreBar label="Average rating" value={feedback.average_rating} max={5} />
                  <p className="muted small">
                    {feedback.count} ratings · {Math.round(feedback.positive_rate * 100)}% positive ·{' '}
                    {Math.round(feedback.negative_rate * 100)}% negative
                  </p>
                  {Object.keys(feedback.by_tag).length > 0 && (
                    <div className="tag-list">
                      {Object.entries(feedback.by_tag).map(([tag, count]) => (
                        <span key={tag} className="pill">
                          {tag}: {count}
                        </span>
                      ))}
                    </div>
                  )}
                </>
              ) : (
                <p className="muted">No feedback in this window.</p>
              )}
            </section>
          </div>

          <section className="card">
            <h3>Hourly volume</h3>
            {(metrics?.series_rows?.length ?? 0) === 0 ? (
              <p className="muted">No datapoints yet. Ask a few questions first.</p>
            ) : (
              <div className="bar-chart">
                {metrics!.series_rows.map((row) => {
                  const value = Number(row['Queries'] ?? 0);
                  const max = Math.max(...metrics!.series_rows.map((r) => Number(r['Queries'] ?? 0)), 1);
                  return (
                    <div key={String(row.hour)} className="bar-column" title={`${row.hour}: ${value} queries`}>
                      <div className="bar" style={{ height: `${Math.max(2, (value / max) * 100)}%` }} />
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </>
      )}

      {tab === 'documents' && (
        <>
          <section className="card">
            <h3>Ingest a document</h3>
            <form className="inline-form" onSubmit={handleIngest}>
              <input
                value={ingestKey}
                onChange={(event) => setIngestKey(event.target.value)}
                placeholder="documents/policies/data-retention.md"
              />
              <button type="submit" className="primary-button" disabled={busy || !ingestKey.trim()}>
                Ingest
              </button>
              <button type="button" className="ghost-button" onClick={() => void handleReindex()} disabled={busy}>
                Reindex all
              </button>
            </form>
            <p className="muted small">Keys are relative to the document bucket. Documents under documents/ are ingested automatically on upload.</p>
          </section>

          <section className="card">
            <h3>Indexed documents</h3>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Title</th>
                    <th>Key</th>
                    <th>Chunks</th>
                    <th>Tokens</th>
                    <th>Classification</th>
                    <th>Groups</th>
                    <th>Ingested</th>
                  </tr>
                </thead>
                <tbody>
                  {documents.map((document) => (
                    <tr key={document.document_id}>
                      <td>{document.title}</td>
                      <td className="mono small">{document.key}</td>
                      <td>{document.chunk_count}</td>
                      <td>{formatNumber(document.total_tokens)}</td>
                      <td>
                        <span className={`pill classification-${document.classification}`}>{document.classification}</span>
                      </td>
                      <td className="small">{(document.allowed_groups ?? []).join(', ')}</td>
                      <td className="small">{formatTime(document.ingested_at)}</td>
                    </tr>
                  ))}
                  {documents.length === 0 && (
                    <tr>
                      <td colSpan={7} className="muted">
                        No documents indexed yet.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {tab === 'audit' && (
        <>
          <section className="card">
            <h3>Hash-chain verification</h3>
            <p className="muted small">
              Each audit record stores the hash of its predecessor. Recomputing the chain detects edits or deletions.
            </p>
            <button type="button" className="primary-button" onClick={() => void handleVerify()} disabled={busy}>
              Verify today&apos;s ledger
            </button>
            {ledgerCheck && (
              <p className={ledgerCheck.valid ? 'success-text' : 'error-text'}>
                {ledgerCheck.valid
                  ? `Chain valid across ${ledgerCheck.count} records.`
                  : `Chain broken at sequence ${ledgerCheck.broken_at}. Investigate immediately.`}
              </p>
            )}
          </section>

          <section className="card">
            <h3>Recent events</h3>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Event</th>
                    <th>Actor</th>
                    <th>Outcome</th>
                    <th>Details</th>
                    <th>Hash</th>
                  </tr>
                </thead>
                <tbody>
                  {audit.map((record) => (
                    <tr key={record.audit_id}>
                      <td className="small">{formatTime(record.timestamp)}</td>
                      <td>
                        <span className="pill">{record.event_type}</span>
                      </td>
                      <td className="small mono">{record.actor}</td>
                      <td className={record.outcome === 'success' ? 'success-text' : 'error-text'}>{record.outcome}</td>
                      <td className="small mono details-cell">{JSON.stringify(record.details ?? {})}</td>
                      <td className="small mono">{record.record_hash?.slice(0, 10)}…</td>
                    </tr>
                  ))}
                  {audit.length === 0 && (
                    <tr>
                      <td colSpan={6} className="muted">
                        No audit records for today.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {tab === 'config' && (
        <section className="card">
          <h3>Runtime configuration</h3>
          {runtime ? (
            <dl className="config-grid">
              <dt>Stage</dt>
              <dd>{runtime.stage}</dd>
              <dt>Version</dt>
              <dd>{runtime.version}</dd>
              <dt>Vector backend</dt>
              <dd>{runtime.vector_backend}</dd>
              <dt>Embedding model</dt>
              <dd className="mono">{runtime.embedding_model}</dd>
              <dt>Guardrail enabled</dt>
              <dd>{runtime.guardrail_enabled ? 'yes' : 'no'}</dd>
              <dt>PII policy</dt>
              <dd>{runtime.pii_policy}</dd>
              <dt>Judge model</dt>
              <dd className="mono">{runtime.judge_model}</dd>
              {Object.entries(runtime.tiers).map(([tier, model]) => (
                <Fragment key={tier}>
                  <dt>{tier} tier</dt>
                  <dd className="mono">{model}</dd>
                </Fragment>
              ))}
              <dt>Budget / request</dt>
              <dd>${runtime.budget_usd_per_request}</dd>
              <dt>Retrieval</dt>
              <dd className="mono small">{JSON.stringify(runtime.retrieval)}</dd>
              <dt>Chunking</dt>
              <dd className="mono small">{JSON.stringify(runtime.chunking)}</dd>
              <dt>Cache</dt>
              <dd className="mono small">{JSON.stringify(runtime.cache)}</dd>
            </dl>
          ) : (
            <p className="muted">Configuration unavailable.</p>
          )}
        </section>
      )}
    </div>
  );
}
