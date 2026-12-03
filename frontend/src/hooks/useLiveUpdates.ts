// Live updates (issue #83): one WebSocket to /api/v1/ws/updates; every
// {"type":"invalidate","keys":[...]} message refetches the named react-query
// keys (the backend mirrors the key names spelled in useApi.ts). Auto-
// reconnects with 1s→30s backoff so a backend restart heals itself. The
// polled hooks keep a slow 30s safety net for deployments where the socket
// can't authenticate (passcode locked out, ADO hub, proxy without ws:true).
import { useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { API_BASE } from '../lib/api';

export function useLiveUpdates() {
  const qc = useQueryClient();
  useEffect(() => {
    let ws: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let backoff = 1000;
    let stopped = false;
    const connect = () => {
      ws = new WebSocket(`${API_BASE.replace(/^http/, 'ws')}/api/v1/ws/updates`);
      ws.onopen = () => { backoff = 1000; };
      ws.onmessage = ({ data }) => {
        const msg = JSON.parse(data);
        if (msg.type === 'invalidate') {
          for (const key of msg.keys) qc.invalidateQueries({ queryKey: key });
        }
      };
      ws.onclose = () => {
        if (stopped) return;
        timer = setTimeout(connect, backoff);
        backoff = Math.min(backoff * 2, 30_000);
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      ws?.close();
    };
  }, [qc]);
}
