import { config } from '../config';
import type {
  AuditRecord,
  DashboardMetrics,
  DocumentRecord,
  FeedbackSummary,
  QueryResponse,
  RuntimeConfig,
  StreamHandlers,
} from '../types';
import { getAccessToken, getIdToken } from './auth';

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

type TokenKind = 'id' | 'access';

async function authedFetch(url: string, init: RequestInit = {}, tokenKind: TokenKind = 'id'): Promise<Response> {
  const token = tokenKind === 'id' ? await getIdToken() : await getAccessToken();
  if (!token) throw new ApiError('Your session has expired. Please sign in again.', 401);

  const headers = new Headers(init.headers);
  headers.set('Authorization', `Bearer ${token}`);
  if (init.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');

  let response: Response;
  try {
    response = await fetch(url, { ...init, headers });
  } catch {
    throw new ApiError('Cannot reach the assistant service. Check your connection and try again.', 0);
  }

  if (!response.ok) {
    let message = response.statusText || `Request failed (${response.status})`;
    try {
      const body = await response.json();
      message = body.message || body.error || message;
    } catch {
      // non-JSON error body; keep the status text
    }
    if (response.status === 401) message = 'Your session has expired. Please sign in again.';
    if (response.status === 403) message = message || 'You do not have permission to do that.';
    throw new ApiError(message, response.status);
  }
  return response;
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await authedFetch(`${config.apiUrl}${path.replace(/^\/+/, '')}`, init, 'id');
  return (await response.json()) as T;
}

// ---------------------------------------------------------------------------
// Querying
// ---------------------------------------------------------------------------
export interface AskPayload {
  query: string;
  conversation_id?: string;
  model_tier?: string;
  top_k?: number;
  stream?: boolean;
}

function dispatchSync(data: QueryResponse, handlers: StreamHandlers): void {
  handlers.onStart?.({ request_id: data.request_id, conversation_id: data.conversation_id });
  handlers.onMeta?.({ model: data.model, tier: data.tier, citations: data.citations, routing: data.routing });
  handlers.onDelta?.(data.answer);
  handlers.onDone?.(data);
}

/** Ask a question, preferring token streaming over the WebSocket API. */
export async function askQuestion(payload: AskPayload, handlers: StreamHandlers): Promise<void> {
  if (!config.streamUrl) {
    const data = await apiFetch<QueryResponse>('query', {
      method: 'POST',
      body: JSON.stringify({ ...payload, stream: false }),
    });
    dispatchSync(data, handlers);
    return;
  }
  await streamQuestion(payload, handlers);
}

/**
 * Stream a query over the API Gateway WebSocket API.
 *
 * The socket carries JSON frames: the first client frame includes the Cognito
 * access token, and the server replies with start/meta/delta/done/error. The
 * token goes in the message body, never in a URL, so it stays out of access
 * logs. If the socket cannot be opened the caller should fall back to REST.
 */
async function streamQuestion(payload: AskPayload, handlers: StreamHandlers): Promise<void> {
  const token = await getAccessToken();
  if (!token) throw new ApiError('Your session has expired. Please sign in again.', 401);

  await new Promise<void>((resolve) => {
    let socket: WebSocket;
    try {
      socket = new WebSocket(config.streamUrl);
    } catch {
      handlers.onError?.('Cannot reach the streaming service.');
      resolve();
      return;
    }

    let finished = false;
    let sawFrame = false;
    let fallingBack = false;
    const timer = window.setTimeout(() => {
      finish(() => handlers.onError?.('The assistant took too long to answer. Please retry.'));
    }, 120_000);

    function finish(after?: () => void): void {
      if (finished) return;
      finished = true;
      window.clearTimeout(timer);
      after?.();
      try {
        socket.close();
      } catch {
        // already closed
      }
      resolve();
    }

    /** A socket that never carried a frame is an infrastructure problem, not
     *  an answer problem: retry over the REST route before showing an error. */
    async function fallbackToRest(): Promise<void> {
      if (finished || fallingBack) return;
      fallingBack = true;
      window.clearTimeout(timer);
      try {
        socket.close();
      } catch {
        // already closed
      }
      try {
        const data = await apiFetch<QueryResponse>('query', {
          method: 'POST',
          body: JSON.stringify({ ...payload, stream: false }),
        });
        dispatchSync(data, handlers);
      } catch (err) {
        handlers.onError?.(err instanceof Error ? err.message : 'Cannot reach the assistant service.');
      } finally {
        finished = true;
        resolve();
      }
    }

    socket.onopen = () => {
      socket.send(JSON.stringify({ action: 'query', token, ...payload, stream: true }));
    };

    socket.onmessage = (message) => {
      let frame: { event?: string; data?: any };
      try {
        frame = JSON.parse(String(message.data));
      } catch {
        return;
      }
      sawFrame = true;
      const data = frame.data ?? {};
      switch (frame.event) {
        case 'start':
          handlers.onStart?.(data);
          break;
        case 'meta':
          handlers.onMeta?.(data);
          break;
        case 'delta':
          if (typeof data.text === 'string') handlers.onDelta?.(data.text);
          break;
        case 'done':
          finish(() => handlers.onDone?.(data as QueryResponse));
          break;
        case 'error':
          finish(() => handlers.onError?.(data.message || 'The assistant could not complete the request.'));
          break;
        default:
          break;
      }
    };

    socket.onerror = () => {
      if (!sawFrame && !finished) {
        void fallbackToRest();
        return;
      }
      finish(() => handlers.onError?.('The connection to the assistant was interrupted.'));
    };

    socket.onclose = () => {
      if (!sawFrame && !finished) {
        void fallbackToRest();
        return;
      }
      finish(() => handlers.onError?.('The connection closed before the answer finished.'));
    };
  });
}

export async function sendFeedback(body: {
  request_id: string;
  conversation_id: string;
  rating: number;
  comment?: string;
  tags?: string[];
  model_id?: string;
}): Promise<void> {
  await apiFetch('feedback', { method: 'POST', body: JSON.stringify(body) });
}

// ---------------------------------------------------------------------------
// Admin / governance
// ---------------------------------------------------------------------------
export function getMetrics(hours = 24, days = 7): Promise<DashboardMetrics> {
  return apiFetch(`admin/metrics?hours=${hours}&days=${days}`);
}

export function getAudit(limit = 50): Promise<{ items: AuditRecord[] }> {
  return apiFetch(`admin/audit?limit=${limit}`);
}

export function verifyAudit(date?: string): Promise<{ valid: boolean; partition: string; count: number; broken_at?: number }> {
  return apiFetch(`admin/audit/verify${date ? `?date=${encodeURIComponent(date)}` : ''}`);
}

export function getDocuments(limit = 100): Promise<{ items: DocumentRecord[] }> {
  return apiFetch(`admin/documents?limit=${limit}`);
}

export function getRuntimeConfig(): Promise<RuntimeConfig> {
  return apiFetch('admin/config');
}

export function getFeedbackSummary(days = 7): Promise<FeedbackSummary> {
  return apiFetch(`feedback/summary?days=${days}`);
}

export function ingestDocument(body: {
  key: string;
  classification?: string;
  allowed_groups?: string[];
  force?: boolean;
}): Promise<Record<string, unknown>> {
  return apiFetch('documents', { method: 'POST', body: JSON.stringify(body) });
}

export function reindexDocuments(limit = 100): Promise<Record<string, unknown>> {
  return apiFetch('documents', { method: 'POST', body: JSON.stringify({ action: 'reindex', limit }) });
}

export function runEvaluation(body: { action: 'pending' | 'single' | 'summary'; request_id?: string; limit?: number; days?: number }): Promise<Record<string, unknown>> {
  return apiFetch('evaluate', { method: 'POST', body: JSON.stringify(body) });
}

export function getHealth(): Promise<Record<string, unknown>> {
  return fetch(`${config.apiUrl}health`).then((r) => r.json());
}
