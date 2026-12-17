import { useEffect, useRef, useState } from 'react';
import Message from '../components/Message';
import { askQuestion, sendFeedback } from '../lib/api';
import type { ChatMessage, Citation } from '../types';

interface Props {
  user: { username: string; email: string; isAdmin: boolean };
}

const EXAMPLES = [
  'How do I request access to a production database?',
  'What is the on-call escalation process for a Sev-1 incident?',
  'Compare the data retention rules for customer logs and internal analytics.',
  'Summarise the onboarding checklist for a new engineer.',
];

function newId(): string {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `id-${Math.random().toString(36).slice(2)}`;
}

export default function Chat({ user }: Props) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState('');
  const [conversationId, setConversationId] = useState<string | undefined>(undefined);
  const [tier, setTier] = useState('auto');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    scrollRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages]);

  function patchMessage(id: string, patch: Partial<ChatMessage>) {
    setMessages((current) => current.map((message) => (message.id === id ? { ...message, ...patch } : message)));
  }

  async function ask(question: string) {
    const text = question.trim();
    if (!text || busy) return;

    setBusy(true);
    setError('');

    const assistantId = newId();
    setMessages((current) => [
      ...current,
      { id: newId(), role: 'user', text },
      { id: assistantId, role: 'assistant', text: '', streaming: true },
    ]);
    setInput('');

    let accumulated = '';
    try {
      await askQuestion(
        {
          query: text,
          conversation_id: conversationId,
          model_tier: tier === 'auto' ? undefined : tier,
        },
        {
          onStart: (data) => setConversationId(data.conversation_id),
          onMeta: (data) => {
            const citations: Citation[] = data.citations ?? [];
            patchMessage(assistantId, { model: data.model, tier: data.tier, citations });
          },
          onDelta: (delta) => {
            accumulated += delta;
            patchMessage(assistantId, { text: accumulated });
          },
          onDone: (data) => {
            patchMessage(assistantId, {
              text: data.answer || accumulated,
              citations: data.citations,
              requestId: data.request_id,
              model: data.model,
              tier: data.tier,
              latencyMs: data.latency_ms,
              costUsd: data.cost_usd,
              cacheHit: data.cache_hit,
              blocked: data.blocked,
              streaming: false,
            });
          },
          onError: (message) => {
            setError(message);
            patchMessage(assistantId, {
              text: accumulated || 'The assistant could not complete that request.',
              streaming: false,
            });
          },
        },
      );
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Something went wrong.';
      setError(message);
      patchMessage(assistantId, {
        text: accumulated || 'The request failed before an answer was produced.',
        streaming: false,
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleFeedback(message: ChatMessage, rating: number, comment?: string) {
    if (!message.requestId) return;
    try {
      await sendFeedback({
        request_id: message.requestId,
        conversation_id: conversationId ?? '',
        rating,
        comment,
        tags: rating <= 2 ? ['answer_quality'] : [],
        model_id: message.model,
      });
      patchMessage(message.id, { feedbackGiven: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Feedback could not be saved.');
    }
  }

  function reset() {
    setMessages([]);
    setConversationId(undefined);
    setError('');
  }

  function onKeyDown(event: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      void ask(input);
    }
  }

  const empty = messages.length === 0;

  return (
    <div className="chat-page">
      <div className="chat-toolbar">
        <div>
          <h2>Ask the knowledge base</h2>
          <p className="muted small">
            Answers are grounded in indexed documents. Signed in as {user.email || user.username}.
          </p>
        </div>
        <div className="toolbar-actions">
          <label className="select-label">
            Model
            <select value={tier} onChange={(event) => setTier(event.target.value)} disabled={busy}>
              <option value="auto">Auto (routed)</option>
              <option value="fast">Fast</option>
              <option value="balanced">Balanced</option>
              <option value="deep">Deep</option>
            </select>
          </label>
          <button type="button" className="ghost-button" onClick={reset} disabled={busy || empty}>
            New conversation
          </button>
        </div>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
          <button type="button" className="ghost-button small-button" onClick={() => setError('')}>
            Dismiss
          </button>
        </div>
      )}

      <div className="chat-scroll">
        {empty ? (
          <div className="empty-state">
            <h3>What would you like to know?</h3>
            <p className="muted">Try one of these, or ask in your own words.</p>
            <div className="example-grid">
              {EXAMPLES.map((example) => (
                <button key={example} type="button" className="example-card" onClick={() => void ask(example)}>
                  {example}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <div className="message-list">
            {messages.map((message) => (
              <Message key={message.id} message={message} onFeedback={handleFeedback} />
            ))}
            <div ref={scrollRef} />
          </div>
        )}
      </div>

      <div className="composer">
        <textarea
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder="Ask about policies, runbooks, architecture, onboarding..."
          rows={2}
          disabled={busy}
        />
        <button type="button" className="primary-button" onClick={() => void ask(input)} disabled={busy || !input.trim()}>
          {busy ? 'Thinking...' : 'Send'}
        </button>
      </div>
      <p className="composer-hint muted small">
        Enter to send, Shift+Enter for a new line. Answers cite their sources; check them before acting.
      </p>
    </div>
  );
}
