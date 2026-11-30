import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';

/**
 * Measures the container so charts draw at their true pixel width.
 *
 * Without this a chart has to pick a fixed viewBox width, and on a wider card
 * the browser scales the whole drawing up — including the type, which then
 * renders at the wrong size. Returns 0 until the first measurement so callers
 * can skip drawing rather than flash a wrong-sized chart.
 */
export function useChartSize(): [React.RefObject<HTMLDivElement | null>, number] {
  const ref = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(0);

  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const measure = () => setWidth(Math.round(node.getBoundingClientRect().width));
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(node);
    return () => ro.disconnect();
  }, []);

  return [ref, width];
}

export interface TipState {
  x: number;
  y: number;
  content: ReactNode;
}

export function useTooltip() {
  const [tip, setTip] = useState<TipState | null>(null);
  const show = useCallback((x: number, y: number, content: ReactNode) => {
    setTip({ x, y, content });
  }, []);
  const hide = useCallback(() => setTip(null), []);
  return { tip, show, hide };
}
