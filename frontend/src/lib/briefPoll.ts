// The latest-brief poll's rule, kept pure so it can be tested without a render.
//  - wait:     no successful poll yet — decide nothing (the ref stays "unseeded")
//  - seed:     the brief that already existed when the app loaded never toasts
//  - same:     nothing new (no brief, or the id already seen)
//  - quiet:    a NEW brief the beat withheld from chat because nothing happened
//              (#202 — nothing completed, decided, pending, nobody out, no agent
//              run). The browser stays quiet too; the caller still records the id
//              so the same brief never announces later.
//  - announce: a new brief with news
import type { Brief } from '../types';

export type BriefPoll = 'wait' | 'seed' | 'same' | 'quiet' | 'announce';

export function briefPoll(seen: string | null | undefined, brief: Brief | null | undefined): BriefPoll {
  if (brief === undefined) return 'wait';
  if (seen === undefined) return 'seed';
  if (!brief || brief.id === seen) return 'same';
  if (brief.content?.quiet) return 'quiet';
  return 'announce';
}
