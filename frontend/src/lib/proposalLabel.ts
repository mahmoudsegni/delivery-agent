// #209's recovery cut is a scope_cut by type — the sprint-risk watchdog drafts it off
// the forecast, and the DM announcing it says "recovery cut". Every queue that labels
// by type says so too; the creep watchdog's own cut ("scope-watch") keeps its label.

/** The label a queue shows: "Recovery cut" for the forecast-sized cut, else the
 *  caller's own type label (the snake_case type, split, by default). */
export function proposalTypeLabel(
  type: string,
  createdByAgent: string | null | undefined,
  fallback: string = type.replace(/_/g, ' '),
): string {
  return type === 'scope_cut' && createdByAgent === 'risk-watch' ? 'Recovery cut' : fallback;
}
