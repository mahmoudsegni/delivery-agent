import { useState } from 'react';
import { CalendarRange } from 'lucide-react';
import { Modal } from '../../ui/Modal';
import { Button } from '../../ui/Button';
import { useCreateSprint, useSprints, useUpdateSprint } from '../../hooks/useApi';
import { errMsg } from '../../lib/helpers';
import type { Sprint } from '../../types';

// Sprints are always two weeks: the window spans 14 calendar days, so the end
// date is start + 13 (inclusive). Matches the backend default in SprintCreate.
const SPRINT_LENGTH_DAYS = 13;

/** Today as a local-timezone YYYY-MM-DD (toISOString would shift near midnight). */
function todayISO(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function addDays(iso: string, days: number): string {
  const d = new Date(`${iso}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function fmtDate(iso: string): string {
  return new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, {
    weekday: 'short', month: 'short', day: 'numeric',
  });
}

/** "Sprint 24" when the highest numbered existing sprint is "Sprint 23". */
function suggestName(names: string[]): string {
  let max = 0;
  for (const n of names) {
    const m = n.match(/(\d+)\s*$/);
    if (m) max = Math.max(max, parseInt(m[1], 10));
  }
  return `Sprint ${max + 1}`;
}

interface SprintFormModalProps {
  onClose: () => void;
  /** Present = edit mode: fixes a name, a goal or a window; never the status. */
  sprint?: Pick<Sprint, 'id' | 'name' | 'goal' | 'start_date' | 'end_date'>;
}

/** Authoring form for a sprint. Creating: only the start date is chosen — every
 *  sprint is a fixed two-week iteration, so the end date is derived. Editing: the
 *  window is sent as read — a tracker milestone's due date is not start + 13. */
export function SprintFormModal({ onClose, sprint }: SprintFormModalProps) {
  const { data: sprints = [] } = useSprints();
  const createSprint = useCreateSprint();
  const updateSprint = useUpdateSprint();

  const suggestion = suggestName(sprints.map((s) => s.name));
  // The suggestion tracks the loaded sprints until the user types their own —
  // or, editing, never: the sprint's real name must win.
  const [typedName, setTypedName] = useState(sprint?.name ?? '');
  const [touched, setTouched] = useState(!!sprint);
  const name = touched ? typedName : suggestion;
  const [goal, setGoal] = useState(sprint?.goal ?? '');
  const [startDate, setStartDate] = useState(sprint?.start_date ?? todayISO());
  const [ownEnd, setOwnEnd] = useState(sprint?.end_date ?? '');
  const [error, setError] = useState<string | null>(null);

  const endDate = sprint ? ownEnd : startDate ? addDays(startDate, SPRINT_LENGTH_DAYS) : '';
  const busy = (sprint ? updateSprint : createSprint).isPending;

  const submit = async () => {
    if (!name.trim()) { setError('Name is required'); return; }
    if (!startDate) { setError('Start date is required'); return; }
    // Neither route checks the order — the form does.
    if (sprint) {
      if (!endDate) { setError('End date is required'); return; }
      if (endDate < startDate) { setError('End date is before the start date'); return; }
    }
    setError(null);
    try {
      const body = { name: name.trim(), goal: goal.trim() || null, start_date: startDate, end_date: endDate };
      if (sprint) await updateSprint.mutateAsync({ sprintId: sprint.id, body });
      else await createSprint.mutateAsync(body);
      onClose();
    } catch (e) {
      setError(errMsg(e, sprint ? 'Failed to save sprint' : 'Failed to create sprint'));
    }
  };

  return (
    <Modal
      title={sprint ? 'Edit Sprint' : 'New Sprint'}
      onClose={onClose}
      width={480}
      footer={
        <>
          <span className="modal-foot-hint">
            {sprint ? 'The status stays — Set active / Complete sprint move it' : 'Starts in planning — activate it when the team kicks off'}
          </span>
          <Button variant="secondary" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button variant="primary" onClick={submit} disabled={busy || !name.trim()}>
            {busy ? (sprint ? 'Saving…' : 'Creating…') : (sprint ? 'Save changes' : 'Create Sprint')}
          </Button>
        </>
      }
    >
      <p className="form-modal-sub">{sprint ? 'Fix the name, the goal or the window.' : 'Plan the next two-week iteration.'}</p>

      {error && (
        <div className="alert alert-error" style={{ marginBottom: 16 }}>{error}</div>
      )}

      <div className="form-group">
        <label className="form-label">Name</label>
        <input
          className="form-input lead"
          value={name}
          onChange={(e) => { setTouched(true); setTypedName(e.target.value); }}
          placeholder={suggestion}
          autoFocus
        />
      </div>

      <div className="form-group">
        <label className="form-label">Goal <span className="form-label-opt">optional</span></label>
        <textarea
          className="form-textarea"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          placeholder="What should this sprint achieve?"
        />
      </div>

      <div className="form-group">
        <label className="form-label">Start date</label>
        <input
          className="form-input"
          type="date"
          value={startDate}
          onChange={(e) => setStartDate(e.target.value)}
        />
      </div>

      {sprint && (
        <div className="form-group">
          <label className="form-label">End date</label>
          <input
            className="form-input"
            type="date"
            value={ownEnd}
            onChange={(e) => setOwnEnd(e.target.value)}
          />
        </div>
      )}

      {startDate && (
        <p style={{
          display: 'flex', alignItems: 'center', gap: 8,
          fontSize: 12.5, color: 'var(--ink-soft)', margin: '2px 0 0',
        }}>
          <CalendarRange size={15} strokeWidth={2.25} />
          <span>{sprint ? 'Window' : 'Two-week sprint'} · {fmtDate(startDate)} → <strong>{fmtDate(endDate)}</strong></span>
        </p>
      )}
    </Modal>
  );
}
