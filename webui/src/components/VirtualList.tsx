import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';

interface Props<T> {
  items: T[];
  itemHeight: number;
  height: number;
  renderItem: (item: T, index: number) => React.ReactNode;
  itemKey: (item: T, index: number) => React.Key;
  className?: string;
  overscan?: number;
  role?: React.AriaRole;
}

/** Fixed-height windowing without a runtime dependency or hidden DOM rows. */
export function VirtualList<T>({
  items,
  itemHeight,
  height,
  renderItem,
  itemKey,
  className,
  overscan = 4,
  role = 'list',
}: Props<T>) {
  const [scrollTop, setScrollTop] = useState(0);
  const latestScrollTop = useRef(0);
  const rafRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
  }, []);

  const onScroll = useCallback((event: React.UIEvent<HTMLDivElement>) => {
    latestScrollTop.current = event.currentTarget.scrollTop;
    if (rafRef.current !== null) return;
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = null;
      const top = latestScrollTop.current;
      React.startTransition(() => setScrollTop(top));
    });
  }, []);

  const start = Math.max(0, Math.floor(scrollTop / itemHeight) - overscan);
  const visibleCount = Math.ceil(height / itemHeight) + overscan * 2;
  const end = Math.min(items.length, start + visibleCount);
  const visible = useMemo(
    () => items.slice(start, end).map((item, offset) => {
      const index = start + offset;
      return (
        <React.Fragment key={itemKey(item, index)}>
          {renderItem(item, index)}
        </React.Fragment>
      );
    }),
    [items, start, end, itemKey, renderItem],
  );

  return (
    <div
      className={className}
      role={role}
      style={{ height, overflowY: 'auto', overflowX: 'hidden' }}
      onScroll={onScroll}
    >
      <div style={{ height: start * itemHeight }} aria-hidden="true" />
      {visible}
      <div style={{ height: Math.max(0, items.length - end) * itemHeight }} aria-hidden="true" />
    </div>
  );
}
