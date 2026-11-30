import { describe, it, expect } from 'vitest';
import { proposalAging } from './proposalAging';
import type { Proposal } from '../types';

const NOW = new Date('2026-11-30T12:00:00Z');
/** Proposal created `hours` before NOW; decided ones reviewed `wait` hours after creation. */
const prop = (
  who: 'agent' | 'human',
  state: Proposal['state'],
  hoursAgo: number,
  waitHours?: number,
): Proposal => ({
  id: `${who}-${state}-${hoursAgo}`,
  type: 'coding_pr',
  state,
  content: null,
  reasoning: null,
  confidence: null,
  created_by_agent: who === 'agent' ? 'northwind-agent' : null,
  reviewed_by: state === 'pending_review' ? null : 'em',
  reviewed_at: waitHours != null
    ? new Date(NOW.getTime() - (hoursAgo - waitHours) * 3_600_000).toISOString()
    : null,
  created_at: new Date(NOW.getTime() - hoursAgo * 3_600_000).toISOString(),
  updated_at: null,
});

describe('proposalAging', () => {
  it('empty list → zero counts, null medians, null ratio, no division errors', () => {
    const a = proposalAging([], NOW);
    expect(a.agent).toEqual({ decided: 0, medianWaitHours: null });
    expect(a.human).toEqual({ decided: 0, medianWaitHours: null });
    expect(a.ratio).toBeNull();
    expect(a.pendingOver24h).toEqual({ agent: 0, human: 0, oldestHours: null });
  });

  it('agent median 8h vs human 4h → ratio 2', () => {
    const a = proposalAging(
      [prop('agent', 'approved', 100, 8), prop('human', 'approved', 100, 4)],
      NOW,
    );
    expect(a.agent.medianWaitHours).toBeCloseTo(8);
    expect(a.human.medianWaitHours).toBeCloseTo(4);
    expect(a.ratio).toBeCloseTo(2);
  });

  it('counts pending >24h by author and reports the oldest pending', () => {
    const a = proposalAging(
      [
        prop('agent', 'pending_review', 30), prop('agent', 'pending_review', 61),
        prop('human', 'pending_review', 48), prop('human', 'pending_review', 5),
      ],
      NOW,
    );
    expect(a.pendingOver24h).toEqual({ agent: 2, human: 1, oldestHours: 61 });
  });

  it('even-count median averages the middle pair', () => {
    const a = proposalAging(
      [prop('agent', 'rejected', 100, 2), prop('agent', 'executed', 100, 6)],
      NOW,
    );
    expect(a.agent).toEqual({ decided: 2, medianWaitHours: 4 });
  });

  it('decided-but-unreviewed (reviewed_at null) is excluded from medians', () => {
    const a = proposalAging(
      [prop('agent', 'approved', 40), prop('human', 'failed', 50, 10)],
      NOW,
    );
    expect(a.agent.decided).toBe(0);
    expect(a.human.decided).toBe(1);
    expect(a.ratio).toBeNull();
  });
});
