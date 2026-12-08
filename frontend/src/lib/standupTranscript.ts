import type { StandupTranscriptResult } from './api';

/** One activity-feed line for a transcript pre-fill; empty segments are omitted. */
export function formatTranscriptResult(r: StandupTranscriptResult): string {
  const parts: string[] = [];
  if (r.drafted.length) parts.push(`Drafted ${r.drafted.length} from the notes (${r.drafted.join(', ')})`);
  if (r.unresolved.length) {
    parts.push(`${r.unresolved.length} speaker${r.unresolved.length === 1 ? '' : 's'} unresolved (${r.unresolved.join(', ')})`);
  }
  if (r.skipped.length) parts.push(`${r.skipped.length} skipped (${r.skipped.join('; ')})`);
  return parts.length ? parts.join(' · ') : 'Nothing drafted from the notes.';
}
