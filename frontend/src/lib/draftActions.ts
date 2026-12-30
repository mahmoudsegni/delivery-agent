// The three approval-gated drafts the Sprint page can start. The rules mirror
// the server's own refusals (sprint_service.draft_retro / _release_notes /
// _scope_cut) so a click that would 400 is a disabled button with the reason.
export type SprintDraftKind = 'retro' | 'release-notes' | 'scope-cut';

export function draftAvailability(
  d: { status: string; completed_tasks: number },
): Record<SprintDraftKind, { enabled: boolean; reason?: string }> {
  return {
    retro: d.status === 'completed' ? { enabled: true } : { enabled: false, reason: 'Needs a completed sprint' },
    'release-notes': d.completed_tasks > 0 ? { enabled: true } : { enabled: false, reason: 'No done work yet' },
    'scope-cut': d.status === 'active' ? { enabled: true } : { enabled: false, reason: 'Applies to the active sprint' },
  };
}

export type SprintLifecycleAction = 'activate' | 'complete' | 'cancel';

// The one lifecycle move a sprint's status allows. A sprint created on the Board
// is "planning" (the switcher says "upcoming") until someone sets it active, and
// nothing but a tracker's dates completes one — so on the demo the retro button
// above stays disabled until this runs.
export function nextLifecycleAction(
  status: string,
): { action: SprintLifecycleAction; label: string } | null {
  if (status === 'planning') return { action: 'activate', label: 'Set active' };
  if (status === 'active') return { action: 'complete', label: 'Complete sprint' };
  return null;
}

// Cancel is the escape hatch beside that one move, behind its own confirm: a
// planning or active sprint can be abandoned, and a cancelled one is terminal —
// no velocity, no retro, nothing left to move.
export function canCancel(status: string): boolean {
  return status === 'planning' || status === 'active';
}

export const DRAFT_BUTTONS: ReadonlyArray<{ kind: SprintDraftKind; label: string }> = [
  { kind: 'retro', label: 'Draft retro' },
  { kind: 'release-notes', label: 'Release notes' },
  { kind: 'scope-cut', label: 'Scope cut' },
];
