import { describe, it, expect } from 'vitest';
import { canCancel, draftAvailability, nextLifecycleAction } from './draftActions';

describe('nextLifecycleAction', () => {
  it('planning → Set active, active → Complete sprint', () => {
    expect(nextLifecycleAction('planning')).toEqual({ action: 'activate', label: 'Set active' });
    expect(nextLifecycleAction('active')).toEqual({ action: 'complete', label: 'Complete sprint' });
  });

  it('completed / cancelled: nothing left to move', () => {
    expect(nextLifecycleAction('completed')).toBeNull();
    expect(nextLifecycleAction('cancelled')).toBeNull();
  });

  it('canCancel: planning and active only — a finished sprint stays finished', () => {
    expect(canCancel('planning')).toBe(true);
    expect(canCancel('active')).toBe(true);
    expect(canCancel('completed')).toBe(false);
    expect(canCancel('cancelled')).toBe(false);
  });
});

describe('draftAvailability', () => {
  it('completed sprint: retro and release notes on, scope cut off (it needs an active sprint)', () => {
    const a = draftAvailability({ status: 'completed', completed_tasks: 4 });
    expect(a.retro.enabled).toBe(true);
    expect(a['release-notes'].enabled).toBe(true);
    expect(a['scope-cut']).toEqual({ enabled: false, reason: 'Applies to the active sprint' });
  });

  it('active sprint with done work: retro off with its reason, scope cut and release notes on', () => {
    const a = draftAvailability({ status: 'active', completed_tasks: 2 });
    expect(a.retro).toEqual({ enabled: false, reason: 'Needs a completed sprint' });
    expect(a['scope-cut'].enabled).toBe(true);
    expect(a['release-notes'].enabled).toBe(true);
  });

  it('active sprint with nothing done: only the scope cut', () => {
    const a = draftAvailability({ status: 'active', completed_tasks: 0 });
    expect(a['scope-cut'].enabled).toBe(true);
    expect(a.retro.enabled).toBe(false);
    expect(a['release-notes']).toEqual({ enabled: false, reason: 'No done work yet' });
  });

  it('planning sprint: all disabled, each with a reason', () => {
    const a = draftAvailability({ status: 'planning', completed_tasks: 0 });
    expect(Object.values(a).every((r) => !r.enabled && r.reason)).toBe(true);
  });
});
