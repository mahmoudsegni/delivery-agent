import { describe, it, expect } from 'vitest';
import { agentShareTrend } from './agentShareTrend';
import type { VelocityPoint } from '../types';

const p = (over: Partial<VelocityPoint>): VelocityPoint => ({
  sprint_id: 's',
  name: 'S',
  start_date: '2026-01-05',
  status: 'completed',
  committed_points: 0,
  completed_points: 0,
  velocity: null,
  in_flight: false,
  agent_done: 0,
  agent_share: null,
  ...over,
});

describe('agentShareTrend', () => {
  it('lists the completed sprints oldest first, in whole percentages', () => {
    expect(
      agentShareTrend([p({ agent_share: 50 }), p({ agent_share: 25.04 }), p({ agent_share: 12.5, in_flight: true })]),
    ).toBe('earlier sprints: 50% → 25%');
  });

  it('says "last sprint" for a single point', () => {
    expect(agentShareTrend([p({ agent_share: 0 })])).toBe('last sprint: 0%');
  });

  it('is empty when no completed sprint has done work yet, or with no history at all', () => {
    expect(agentShareTrend([p({ agent_share: null }), p({ agent_share: 10, in_flight: true })])).toBe('');
    expect(agentShareTrend(undefined)).toBe('');
  });
});
