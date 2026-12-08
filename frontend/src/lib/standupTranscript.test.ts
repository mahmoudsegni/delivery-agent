import { describe, it, expect } from 'vitest';
import { formatTranscriptResult } from './standupTranscript';

const r = (drafted: string[], unresolved: string[], skipped: string[]) => ({ drafted, unresolved, skipped });

describe('formatTranscriptResult', () => {
  it('all three segments → full line, names joined by ", "', () => {
    expect(formatTranscriptResult(
      r(['Sarah Chen', 'Jonah Klein', 'Priya Nair'], ['Jonah'], ['Jonah Klein: no Telegram link']),
    )).toBe(
      'Drafted 3 from the notes (Sarah Chen, Jonah Klein, Priya Nair) · 1 speaker unresolved (Jonah) · 1 skipped (Jonah Klein: no Telegram link)',
    );
  });

  it('empty segment is absent; plural speakers', () => {
    const line = formatTranscriptResult(r(['A', 'B'], ['Jonah', 'Priya'], []));
    expect(line).toBe('Drafted 2 from the notes (A, B) · 2 speakers unresolved (Jonah, Priya)');
    expect(line).not.toContain('skipped');
  });

  it('skipped strings pass through verbatim', () => {
    expect(formatTranscriptResult(r([], [], ['X: already answered or marked out', 'Y: no Telegram link'])))
      .toBe('2 skipped (X: already answered or marked out; Y: no Telegram link)');
  });

  it('all empty → nothing drafted', () => {
    expect(formatTranscriptResult(r([], [], []))).toBe('Nothing drafted from the notes.');
  });
});
