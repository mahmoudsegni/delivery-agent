import type { Proposal } from '../types';

/**
 * Decision-wait aging split, agent vs human — answers the LinearB question
 * ("agent work waits longer for review") on our own proposal queue. Pure math
 * over the fields GET /agent/proposals already returns; no fetch, no clock
 * reads except the injectable `now` (tests pass a fixed one).
 */
export interface AgingSplit {
  decided: number;
  medianWaitHours: number | null;
}

export interface ProposalAging {
  agent: AgingSplit;
  human: AgingSplit;
  /** agent median ÷ human median, when both exist. */
  ratio: number | null;
  pendingOver24h: { agent: number; human: number; oldestHours: number | null };
}

const DECIDED = new Set(['approved', 'rejected', 'executed', 'failed']);

const hours = (from: string, to: string) =>
  (new Date(to).getTime() - new Date(from).getTime()) / 3_600_000;

/** Median of sorted-agnostic input: middle element, even count → mean of the pair. */
function median(xs: number[]): number | null {
  if (xs.length === 0) return null;
  const s = [...xs].sort((a, b) => a - b);
  const mid = s.length >> 1;
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

export function proposalAging(proposals: Proposal[], now = new Date()): ProposalAging {
  const waits: Record<'agent' | 'human', number[]> = { agent: [], human: [] };
  const pending: { who: 'agent' | 'human'; ageHours: number }[] = [];
  for (const p of proposals) {
    const who = p.created_by_agent != null ? 'agent' : 'human';
    if (DECIDED.has(p.state) && p.reviewed_at) waits[who].push(hours(p.created_at, p.reviewed_at));
    if (p.state === 'pending_review')
      pending.push({ who, ageHours: hours(p.created_at, now.toISOString()) });
  }

  const over = pending.filter((x) => x.ageHours > 24);
  const oldest = pending.length ? Math.max(...pending.map((x) => x.ageHours)) : null;
  const medians = { agent: median(waits.agent), human: median(waits.human) };

  return {
    agent: { decided: waits.agent.length, medianWaitHours: medians.agent },
    human: { decided: waits.human.length, medianWaitHours: medians.human },
    ratio: medians.agent != null && medians.human != null ? medians.agent / medians.human : null,
    pendingOver24h: {
      agent: over.filter((x) => x.who === 'agent').length,
      human: over.filter((x) => x.who === 'human').length,
      // ponytail: oldest over all pending, not just >24h — same value whenever the line shows
      oldestHours: oldest,
    },
  };
}
