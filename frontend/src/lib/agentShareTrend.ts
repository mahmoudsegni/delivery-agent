import type { VelocityPoint } from '../types';

/**
 * The agent share across the sprints before the in-flight one, oldest first —
 * "10% → 18%" — or '' when no completed sprint has done work yet.
 */
export function agentShareTrend(points: VelocityPoint[] | undefined): string {
  const shares = (points ?? [])
    .filter((p) => !p.in_flight && p.agent_share != null)
    .map((p) => Math.round(p.agent_share as number));
  if (!shares.length) return '';
  return `${shares.length === 1 ? 'last sprint' : 'earlier sprints'}: ${shares.map((s) => `${s}%`).join(' → ')}`;
}
