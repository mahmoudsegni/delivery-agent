import { describe, it, expect } from 'vitest';
import { briefPoll } from './briefPoll';
import type { Brief } from '../types';

const brief = (over: Partial<Brief> = {}): Brief => ({
  id: 'b1',
  brief_date: '2027-01-01',
  headline: 'A quiet start to the year',
  content: { quiet: true },
  created_at: '2027-01-01T06:00:00Z',
  ...over,
});

describe('briefPoll', () => {
  it('no successful poll yet decides nothing; the first poll only seeds', () => {
    expect(briefPoll(undefined, undefined)).toBe('wait');
    expect(briefPoll(undefined, brief())).toBe('seed');
    expect(briefPoll(undefined, null)).toBe('seed');
  });

  it('the same brief — or none — is nothing new', () => {
    expect(briefPoll('b1', brief())).toBe('same');
    expect(briefPoll('b1', null)).toBe('same');
    expect(briefPoll(null, null)).toBe('same');
  });

  it('a new brief the beat withheld from chat is withheld from the bell too (#202)', () => {
    expect(briefPoll('b0', brief())).toBe('quiet');
    expect(briefPoll(null, brief())).toBe('quiet');
  });

  it('a new brief with news announces — whatever came before it', () => {
    expect(briefPoll('b0', brief({ content: { quiet: false } }))).toBe('announce');
    expect(briefPoll('b0', brief({ content: null }))).toBe('announce'); // a brief from before #202
    expect(briefPoll(null, brief({ content: { shipped: ['#12'] } }))).toBe('announce');
  });
});
