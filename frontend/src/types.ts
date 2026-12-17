export interface Citation {
  index: number;
  chunk_id: string;
  document_id: string;
  title: string;
  section?: string;
  source?: string;
  score: number;
}

export interface RoutingInfo {
  tier: string;
  model: string;
  reason: string;
  complexity: number;
  question_type: string;
  signals: string[];
  max_tokens: number;
  estimated_cost_usd: number;
  downgraded_for_budget?: boolean;
  fallback_used?: boolean;
  attempted_models?: string[];
  cached?: boolean;
}

export interface UsageInfo {
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
}

export interface RetrievalInfo {
  hit_count?: number;
  confidence?: number;
  context_tokens?: number;
  diagnostics?: Record<string, unknown>;
  cache_hit?: boolean;
}

export interface SafetyInfo {
  input?: Record<string, unknown>;
  output?: Record<string, unknown>;
  guardrail_action?: string;
  reason?: string;
  pii_types?: string[];
}

export interface QueryResponse {
  request_id: string;
  conversation_id: string;
  answer: string;
  citations: Citation[];
  model: string;
  tier: string;
  routing: RoutingInfo;
  usage: UsageInfo;
  cost_usd: number;
  latency_ms: number;
  retrieval: RetrievalInfo;
  cache_hit: boolean;
  blocked: boolean;
  fallback_used: boolean;
  safety: SafetyInfo;
}

export interface StreamHandlers {
  onStart?: (data: { request_id: string; conversation_id: string }) => void;
  onMeta?: (data: { model: string; tier: string; citations: Citation[]; routing: RoutingInfo }) => void;
  onDelta?: (text: string) => void;
  onDone?: (data: QueryResponse) => void;
  onError?: (message: string) => void;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  citations?: Citation[];
  requestId?: string;
  model?: string;
  tier?: string;
  latencyMs?: number;
  costUsd?: number;
  cacheHit?: boolean;
  blocked?: boolean;
  streaming?: boolean;
  feedbackGiven?: boolean;
}

export interface FeedbackSummary {
  window_days: number;
  count: number;
  average_rating: number;
  positive_rate: number;
  negative_rate: number;
  by_tag: Record<string, number>;
  recent: Array<Record<string, unknown>>;
}

export interface EvaluationSummary {
  window_days: number;
  count: number;
  scored_count: number;
  average_overall: number;
  average_faithfulness: number;
  average_relevance: number;
  average_completeness: number;
  average_citation_support: number;
  below_threshold: number;
}

export interface DashboardMetrics {
  window_hours: number;
  window_days: number;
  performance: {
    window_hours: number;
    metrics: Record<string, number>;
    series: Record<string, Array<{ timestamp: string; value: number }>>;
    available: boolean;
    error?: string;
  };
  series_rows: Array<Record<string, number | string>>;
  quality: EvaluationSummary | { error: string };
  feedback: FeedbackSummary | { error: string };
  corpus: {
    documents?: number;
    chunks?: number;
    total_tokens?: number;
    by_classification?: Record<string, number>;
    error?: string;
  };
}

export interface DocumentRecord {
  document_id: string;
  key: string;
  title: string;
  chunk_count: number;
  total_tokens: number;
  classification: string;
  allowed_groups: string[];
  ingested_at: number;
  owner?: string;
  department?: string;
}

export interface AuditRecord {
  audit_id: string;
  timestamp: number;
  event_type: string;
  actor: string;
  action: string;
  outcome: string;
  request_id?: string;
  details?: Record<string, unknown>;
  record_hash: string;
}

export interface RuntimeConfig {
  version: string;
  stage: string;
  tiers: Record<string, string>;
  fallback_chain: Record<string, string[]>;
  judge_model: string;
  embedding_model: string;
  vector_backend: string;
  guardrail_enabled: boolean;
  pii_policy: string;
  retrieval: Record<string, unknown>;
  chunking: Record<string, unknown>;
  cache: Record<string, unknown>;
  budget_usd_per_request: number;
}
