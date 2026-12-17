import { Fragment, useState } from 'react';
import type { ChatMessage } from '../types';

interface Props {
  message: ChatMessage;
  onFeedback: (message: ChatMessage, rating: number, comment?: string) => Promise<void>;
}

function CitationChip({ index, citations }: { index: number; citations?: ChatMessage['citations'] }) {
  const citation = citations?.find((item) => item.index === index);
  const label = citation
    ? `${citation.title}${citation.section ? ` › ${citation.section}` : ''}${citation.source ? ` (${citation.source})` : ''}`
    : `Source ${index}`;
  return (
    <span className="citation-chip" title={label}>
      {index}
    </span>
  );
}

function renderInline(text: string, citations?: ChatMessage['citations']) {
  const parts = text.split(/(\[\d+\])/g);
  return parts.map((part, position) => {
    const match = /^\[(\d+)\]$/.exec(part);
    if (match) return <CitationChip key={position} index={Number(match[1])} citations={citations} />;
    return <Fragment key={position}>{part}</Fragment>;
  });
}

function RenderedText({ text, citations }: { text: string; citations?: ChatMessage['citations'] }) {
  const blocks = text.split(/```/g);
  return (
    <div className="message-text">
      {blocks.map((block, index) => {
        if (index % 2 === 1) {
          return (
            <pre key={index} className="code-block">
              <code>{block.replace(/^[a-zA-Z0-9]*\n/, '')}</code>
            </pre>
          );
        }
        return block
          .split(/\n{2,}/)
          .filter((paragraph) => paragraph.trim())
          .map((paragraph, paragraphIndex) => (
            <p key={`${index}-${paragraphIndex}`}>{renderInline(paragraph, citations)}</p>
          ));
      })}
    </div>
  );
}

export default function Message({ message, onFeedback }: Props) {
  const [comment, setComment] = useState('');
  const [showComment, setShowComment] = useState(false);
  const [sending, setSending] = useState(false);

  async function submit(rating: number) {
    if (rating >= 4) {
      setSending(true);
      try {
        await onFeedback(message, rating);
      } finally {
        setSending(false);
      }
      return;
    }
    setShowComment(true);
  }

  async function submitNegative() {
    setSending(true);
    try {
      await onFeedback(message, 1, comment.trim() || undefined);
      setShowComment(false);
      setComment('');
    } finally {
      setSending(false);
    }
  }

  const isUser = message.role === 'user';

  return (
    <div className={`message-row ${isUser ? 'user' : 'assistant'}`}>
      <div className={`avatar ${isUser ? 'user-avatar' : 'bot-avatar'}`} aria-hidden="true">
        {isUser ? 'You' : 'A'}
      </div>

      <div className="message-body">
        {message.text ? (
          <RenderedText text={message.text} citations={message.citations} />
        ) : (
          <span className="typing" aria-label="Thinking">
            <i />
            <i />
            <i />
          </span>
        )}

        {!isUser && !message.streaming && (message.model || message.latencyMs !== undefined) && (
          <div className="message-meta">
            {message.tier && <span className={`pill tier-${message.tier}`}>{message.tier}</span>}
            {message.model && <span className="mono">{message.model}</span>}
            {message.latencyMs !== undefined && <span>{Math.round(message.latencyMs)} ms</span>}
            {message.costUsd !== undefined && message.costUsd > 0 && <span>${message.costUsd.toFixed(5)}</span>}
            {message.cacheHit && <span className="pill">cached</span>}
            {message.blocked && <span className="pill pill-warn">blocked by policy</span>}
          </div>
        )}

        {!isUser && !!message.citations?.length && !message.blocked && (
          <details className="sources">
            <summary>{message.citations.length} sources</summary>
            <ol>
              {message.citations.map((citation) => (
                <li key={citation.chunk_id || citation.index}>
                  <span className="source-title">{citation.title}</span>
                  {citation.section && <span className="source-section"> › {citation.section}</span>}
                  {citation.source && <span className="source-path mono"> {citation.source}</span>}
                  <span className="source-score">score {citation.score.toFixed(3)}</span>
                </li>
              ))}
            </ol>
          </details>
        )}

        {!isUser && !message.streaming && message.requestId && !message.blocked && (
          <div className="feedback">
            {message.feedbackGiven ? (
              <span className="muted small">Thanks for the feedback.</span>
            ) : (
              <>
                <span className="muted small">Was this answer useful?</span>
                <button
                  type="button"
                  className="icon-button"
                  disabled={sending}
                  onClick={() => submit(5)}
                  aria-label="Helpful"
                  title="Helpful"
                >
                  👍
                </button>
                <button
                  type="button"
                  className="icon-button"
                  disabled={sending}
                  onClick={() => submit(1)}
                  aria-label="Not helpful"
                  title="Not helpful"
                >
                  👎
                </button>
              </>
            )}
            {showComment && !message.feedbackGiven && (
              <div className="feedback-comment">
                <input
                  value={comment}
                  onChange={(event) => setComment(event.target.value)}
                  placeholder="What was wrong? (optional)"
                  maxLength={500}
                />
                <button type="button" className="primary-button small-button" disabled={sending} onClick={submitNegative}>
                  Send
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
