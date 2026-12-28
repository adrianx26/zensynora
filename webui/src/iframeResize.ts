export const DEFAULT_IFRAME_MIN_HEIGHT = 180;
export const DEFAULT_IFRAME_MAX_HEIGHT = 1600;

export function clampIframeHeight(
  height: number,
  minHeight = DEFAULT_IFRAME_MIN_HEIGHT,
  maxHeight = DEFAULT_IFRAME_MAX_HEIGHT,
): number {
  if (!Number.isFinite(height) || height <= 0) return minHeight;
  return Math.max(minHeight, Math.min(maxHeight, Math.round(height)));
}

export function extractIframeMessageHeight(data: unknown): number | null {
  if (!data || typeof data !== 'object') return null;
  const obj = data as Record<string, unknown>;
  const type = typeof obj.type === 'string' ? obj.type.toLowerCase() : '';
  if (type && type !== 'resize' && type !== 'iframe-resize' && type !== 'zensynora:iframe-resize') {
    return null;
  }
  const raw = obj.height ?? obj.scrollHeight;
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) return raw;
  return null;
}

export function measureSameOriginIframeHeight(iframe: HTMLIFrameElement): number | null {
  try {
    const doc = iframe.contentDocument;
    if (!doc) return null;
    const bodyHeight = doc.body?.scrollHeight ?? 0;
    const docHeight = doc.documentElement?.scrollHeight ?? 0;
    const measured = Math.max(bodyHeight, docHeight);
    return measured > 0 ? measured : null;
  } catch {
    // Cross-origin iframes cannot be read directly; rely on postMessage / manual resize.
    return null;
  }
}

/**
 * Automatically enables auto-resize (same-origin ResizeObserver + postMessage)
 * and manual vertical resize on any <iframe> inside `root` that is not already
 * managed by <ResizableIframe>.
 */
export function attachIframeAutoResize(root: HTMLElement): () => void {
  const cleanups = new Map<HTMLIFrameElement, () => void>();

  const enhance = (iframe: HTMLIFrameElement) => {
    if (cleanups.has(iframe) || iframe.dataset.resizableManaged === 'true') return;
    iframe.dataset.resizableManaged = 'true';
    iframe.classList.add('resizable-iframe-native');

    let resizeObserver: ResizeObserver | null = null;
    let manualOverride = false;

    const applyHeight = (raw: number) => {
      if (manualOverride) return;
      const next = clampIframeHeight(raw);
      iframe.style.height = `${next}px`;
    };

    const syncSameOrigin = () => {
      const measured = measureSameOriginIframeHeight(iframe);
      if (measured !== null) applyHeight(measured);
    };

    const onLoad = () => {
      syncSameOrigin();
      try {
        const doc = iframe.contentDocument;
        if (doc && typeof ResizeObserver !== 'undefined') {
          resizeObserver?.disconnect();
          resizeObserver = new ResizeObserver(() => syncSameOrigin());
          if (doc.documentElement) resizeObserver.observe(doc.documentElement);
          if (doc.body) resizeObserver.observe(doc.body);
        }
      } catch {
        // Cross-origin frame
      }
    };

    const onMessage = (ev: MessageEvent) => {
      if (ev.source !== iframe.contentWindow) return;
      const h = extractIframeMessageHeight(ev.data);
      if (h !== null) applyHeight(h);
    };

    const onPointerUp = () => {
      const inlineH = parseFloat(iframe.style.height || '');
      if (Number.isFinite(inlineH) && inlineH > 0 && Math.abs(iframe.getBoundingClientRect().height - inlineH) > 4) {
        manualOverride = true;
      }
    };

    iframe.addEventListener('load', onLoad);
    iframe.addEventListener('pointerup', onPointerUp);
    window.addEventListener('message', onMessage);
    if (iframe.contentDocument?.readyState === 'complete') {
      onLoad();
    }

    cleanups.set(iframe, () => {
      iframe.removeEventListener('load', onLoad);
      iframe.removeEventListener('pointerup', onPointerUp);
      window.removeEventListener('message', onMessage);
      resizeObserver?.disconnect();
    });
  };

  const scan = (node: ParentNode) => {
    if (node instanceof HTMLIFrameElement) enhance(node);
    node.querySelectorAll?.('iframe').forEach(enhance);
  };

  scan(root);

  const observer = new MutationObserver(mutations => {
    for (const m of mutations) {
      m.addedNodes.forEach(node => {
        if (node instanceof HTMLElement) scan(node);
      });
      m.removedNodes.forEach(node => {
        if (node instanceof HTMLIFrameElement) {
          cleanups.get(node)?.();
          cleanups.delete(node);
        } else if (node instanceof HTMLElement) {
          node.querySelectorAll('iframe').forEach(el => {
            cleanups.get(el)?.();
            cleanups.delete(el);
          });
        }
      });
    }
  });

  observer.observe(root, { childList: true, subtree: true });

  return () => {
    observer.disconnect();
    cleanups.forEach(fn => fn());
    cleanups.clear();
  };
}
