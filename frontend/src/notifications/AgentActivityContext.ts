import { createContext, useContext } from 'react';

export type EventTone = 'info' | 'success' | 'error';

export interface AgentEvent {
  id: number;
  // Run coordinates — absent for non-run events (e.g. a morning brief).
  runId?: string;
  taskId?: string;
  kind: 'started' | 'pr_open' | 'merged' | 'failed' | 'brief';
  tone: EventTone;
  title: string;
  detail: string;
  at: Date;
}

export type Toast = AgentEvent;

interface AgentActivityValue {
  events: AgentEvent[];
  unreadCount: number;
  markAllRead: () => void;
  toasts: Toast[];
  dismissToast: (id: number) => void;
  activeRunCount: number;
  openPrCount: number;
  openPrs: () => void;
  openBriefs: () => void;
}

export const AgentActivityContext = createContext<AgentActivityValue | null>(null);

export function useAgentActivity(): AgentActivityValue {
  const ctx = useContext(AgentActivityContext);
  if (!ctx) throw new Error('useAgentActivity must be used inside AgentActivityProvider');
  return ctx;
}

/** Safe variant for components that also render outside the provider
 *  (e.g. Sidebar is reused by the ADO bundle, which has no provider). */
export function useAgentActivityOptional(): AgentActivityValue | null {
  return useContext(AgentActivityContext);
}
