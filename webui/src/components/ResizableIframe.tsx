import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  clampIframeHeight,
  DEFAULT_IFRAME_MAX_HEIGHT,
  DEFAULT_IFRAME_MIN_HEIGHT,
  extractIframeMessageHeight,
  measureSameOriginIframeHeight,
} from '../iframeResize';

interface ResizableIframeProps extends React.IframeHTMLAttributes<HTMLIFrameElement> {
  minHeight?: number;
  maxHeight?: number;
  initialHeight?: number;
  autoResize?: boolean;
}

const ResizableIframe: React.FC<ResizableIframeProps> = ({
  minHeight = DEFAULT_IFRAME_MIN_HEIGHT,
  maxHeight = DEFAULT_IFRAME_MAX_HEIGHT,
  initialHeight = 320,
  autoResize = true,
  className = '',
  style,
  onLoad,
  title = 'Embedded content',
  ...rest
}) => {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState<number>(() => clampIframeHeight(initialHeight, minHeight, maxHeight));
  const [manual, setManual] = useState(false);
  const [dragging, setDragging] = useState(false);

  const syncHeight = useCallback(() => {
    if (!autoResize || manual || !iframeRef.current) return;
    const measured = measureSameOriginIframeHeight(iframeRef.current);
    if (measured !== null) {
      setHeight(clampIframeHeight(measured, minHeight, maxHeight));
    }
  }, [autoResize, manual, minHeight, maxHeight]);

  useEffect(() => {
    if (!autoResize || manual) return;
    const onMessage = (ev: MessageEvent) => {
      if (!iframeRef.current || ev.source !== iframeRef.current.contentWindow) return;
      const next = extractIframeMessageHeight(ev.data);
      if (next !== null) {
        setHeight(clampIframeHeight(next, minHeight, maxHeight));
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [autoResize, manual, minHeight, maxHeight]);

  const handleLoad: React.ReactEventHandler<HTMLIFrameElement> = e => {
    syncHeight();
    onLoad?.(e);
  };

  const startDrag: React.PointerEventHandler<HTMLButtonElement> = e => {
    e.preventDefault();
    const startY = e.clientY;
    const startH = height;
    setManual(true);
    setDragging(true);

    const onMove = (ev: PointerEvent) => {
      setHeight(clampIframeHeight(startH + (ev.clientY - startY), minHeight, maxHeight));
    };
    const onUp = () => {
      setDragging(false);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  };

  const onHandleKeyDown: React.KeyboardEventHandler<HTMLButtonElement> = e => {
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      e.preventDefault();
      const delta = e.key === 'ArrowDown' ? 24 : -24;
      setManual(true);
      setHeight(h => clampIframeHeight(h + delta, minHeight, maxHeight));
    }
  };

  const resetAuto = () => {
    setManual(false);
    const measured = iframeRef.current ? measureSameOriginIframeHeight(iframeRef.current) : null;
    setHeight(clampIframeHeight(measured ?? initialHeight, minHeight, maxHeight));
  };

  return (
    <div className={`resizable-iframe-shell ${dragging ? 'dragging' : ''} ${className}`.trim()}>
      <iframe
        ref={iframeRef}
        title={title}
        data-resizable-managed="true"
        className="resizable-iframe-frame"
        style={{ ...style, height: `${height}px` }}
        onLoad={handleLoad}
        {...rest}
      />
      <div className="resizable-iframe-bar">
        <button
          type="button"
          className="resizable-iframe-handle"
          aria-label="Resize frame height"
          title="Drag or use Up/Down arrows to resize"
          onPointerDown={startDrag}
          onKeyDown={onHandleKeyDown}
        >
          <span className="resizable-iframe-grip" aria-hidden />
        </button>
        <div className="resizable-iframe-meta">
          <span className="muted small">{height}px</span>
          {manual && autoResize && (
            <button type="button" className="ghost-btn small" onClick={resetAuto}>
              Auto
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

export default ResizableIframe;
