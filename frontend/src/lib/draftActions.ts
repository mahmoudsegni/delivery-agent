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

export const DRAFT_BUTTONS: ReadonlyArray<{ kind: SprintDraftKind; label: string }> = [
  { kind: 'retro', label: 'Draft retro' },
  { kind: 'release-notes', label: 'Release notes' },
  { kind: 'scope-cut', label: 'Scope cut' },
];
