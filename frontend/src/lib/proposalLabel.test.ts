import { describe, it, expect } from 'vitest';
import { proposalTypeLabel } from './proposalLabel';

describe('proposalTypeLabel', () => {
  it('the risk-watch scope cut is the recovery cut the DM announced', () => {
    expect(proposalTypeLabel('scope_cut', 'risk-watch')).toBe('Recovery cut');
    expect(proposalTypeLabel('scope_cut', 'risk-watch', 'Scope change')).toBe('Recovery cut');
  });

  it("the creep watchdog's cut and a human's keep the type label", () => {
    expect(proposalTypeLabel('scope_cut', 'scope-watch')).toBe('scope cut');
    expect(proposalTypeLabel('scope_cut', null)).toBe('scope cut');
    expect(proposalTypeLabel('scope_cut', undefined, 'Scope change')).toBe('Scope change');
  });

  it('every other type is the split snake_case name, whatever drafted it', () => {
    expect(proposalTypeLabel('coding_pr', 'coding-agent')).toBe('coding pr');
    expect(proposalTypeLabel('release_notes', 'risk-watch')).toBe('release notes');
  });
});
