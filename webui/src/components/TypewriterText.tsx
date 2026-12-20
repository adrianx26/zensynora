/**
 * TypewriterText — character-level streaming reveal for agent responses.
 *
 * The chat WebSocket delivers text in *chunks* (the LLM provider's natural
 * unit, often a few tokens at a time). Rendering each chunk verbatim
 * causes the UI to jump in bursts — perceptually less smooth than
 * ChatGPT-style character-by-character reveal.
 *
 * This component buffers the incoming string and drains it into the DOM
 * one character at a time at a configurable cadence. When ``active`` is
 * false (streaming finished, or static content), it renders the text
 * directly with no animation overhead.
 *
 * Props:
 *   text:      the *full* current text (the parent keeps appending chunks)
 *   active:    whether the message is still streaming
 *   charsPerSecond: reveal speed; default 60 cps balances smoothness vs.
 *                   keeping up with fast providers without backlog
 *   onCaughtUp: optional callback fired when the displayed text catches
 *               up with the buffered text (useful for autoscroll cues)
 *
 * Implementation notes:
 *   * Uses a single rAF-driven interval rather than one timer per char,
 *     so 1000-char messages don't queue 1000 setTimeouts.
 *   * If ``text`` shrinks (parent reset / new turn), we reset the cursor —
 *     no flashing of stale characters.
 *   * The cursor blink is CSS-driven (no React state churn).
 */

import React, { useEffect, useRef, useState } from 'react';

interface Props {
  text: string;
  active: boolean;
  charsPerSecond?: number;
  onCaughtUp?: () => void;
}

const TypewriterText: React.FC<Props> = ({
  text,
  active,
  charsPerSecond = 60,
  onCaughtUp,
}) => {
  const [cursor, setCursor] = useState({ length: active ? 0 : text.length, text, active });
  const lastTickRef = useRef<number | null>(null);
  const remainderRef = useRef(0);

  // Adjust state during render so a reset never paints stale text.
  let visibleLen = cursor.length;
  if (cursor.text !== text || cursor.active !== active) {
    visibleLen = !active ? text.length
      : !cursor.active || text.length < cursor.text.length ? 0
      : cursor.length;
    setCursor({ length: visibleLen, text, active });
  }

  // The reveal loop. Only runs while streaming AND we're behind the buffer.
  useEffect(() => {
    if (!active) return;
    if (visibleLen >= text.length) return;

    let raf: number;
    const tick = (now: number) => {
      const dt = lastTickRef.current === null ? 0 : now - lastTickRef.current;
      lastTickRef.current = now;
      remainderRef.current += Math.max(0, charsPerSecond) * dt / 1000;
      const advance = Math.floor(remainderRef.current);
      if (!advance) { raf = requestAnimationFrame(tick); return; }
      remainderRef.current -= advance;
      const next = Math.min(visibleLen + advance, text.length);
      setCursor({ length: next, text, active });
      if (next === text.length) onCaughtUp?.();
    };
    raf = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(raf);
    };
  }, [active, text, visibleLen, charsPerSecond, onCaughtUp]);

  useEffect(() => {
    if (!active || visibleLen >= text.length) {
      lastTickRef.current = null;
      remainderRef.current = 0;
    }
  }, [active, visibleLen, text.length]);

  const displayed = text.slice(0, visibleLen);
  const isCatchingUp = active && visibleLen < text.length;

  return (
    <span className="typewriter-text">
      {displayed}
      {active && (
        <span
          className={'typewriter-cursor' + (isCatchingUp ? ' typing' : '')}
          aria-hidden="true"
        >
          ▋
        </span>
      )}
    </span>
  );
};

export default TypewriterText;
