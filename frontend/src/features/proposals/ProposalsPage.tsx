import { useState, useEffect } from 'react';
import { RefreshCw, Brain, Gauge, ClipboardList, Hourglass, Wrench, CheckCircle2, Check, X, ClipboardCheck, GitPullRequest, GitMerge, Pencil } from 'lucide-react';
import { Button } from '../../ui/Button';
import { Badge, type Tone } from '../../ui/Badge';
import { Modal } from '../../ui/Modal';
import { EmptyState } from '../../ui/EmptyState';
import { apiFetch, mergeCodingRun, reviseCodingRun, updateProposal } from '../../lib/api';
import { errMsg } from '../../lib/helpers';
import { proposalTypeLabel } from '../../lib/proposalLabel';

type Proposal = {
  id: string;
  type: string;
  state: string;
  content: Record<string, unknown> | null;
  reasoning: string | null;
  confidence: string | null;
  created_by_agent: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  created_at: string;
  updated_at: string;
  execution_result?: ExecutionOutcome | null;
};

/** One graded acceptance criterion — CodingRunService._check_spec, in spec order. */
type SpecCriterion = { text: string; met: boolean | null; note?: string };

/** Content of a coding_pr proposal (written by the backend when the PR opens). */
type CodingPrContent = {
  run_id?: string;
  branch?: string | null;
  pr_url?: string | null;
  diff_summary?: string | null;
  diff?: string | null;
  criteria?: SpecCriterion[];
  spec_check_note?: string | null;
};

/** What approving actually did — proposal_executor's receipt. */
type ExecutionOutcome = {
  action?: 'notify_owners' | 'apply_in_ado' | 'apply_in_tracker' | 'write_acceptance_drafts';
  sent?: string[];
  moved?: string[];
  written?: string[];
  pushed?: string[];
  skipped?: string[];
  failed?: string[];
  targetSprint?: string | null;
  items?: { item: string; title: string | null; url: string | null }[];
  note?: string;
  error?: string;
  approval_reason?: string;
  rejection_reason?: string;
  edited_before_approval?: boolean;
  edited_by?: string;
};

const STATE_TONE: Record<string, Tone> = {
  approved: 'success',
  rejected: 'danger',
  pending_review: 'orange',
  draft: 'neutral',
  executed: 'blue',
  failed: 'danger',
};

const STATE_LABEL: Record<string, string> = {
  pending_review: 'Pending Review',
  approved: 'Approved',
  rejected: 'Rejected',
  draft: 'Draft',
  executed: 'Executed',
  failed: 'Failed',
};

const FILTERS = ['all', 'pending_review', 'approved', 'rejected', 'draft'];

const stateLabel = (s: string) => STATE_LABEL[s] || s;
const stateTone = (s: string) => STATE_TONE[s] || 'neutral';
const confidenceTone = (c: string): Tone => (c === 'high' ? 'success' : c === 'medium' ? 'orange' : 'danger');
const formatDate = (d: string) => new Date(d).toLocaleString();
/** The LLM-drafted text a reviewer may fix before approving: [content key, text]. */
const editableText = (c: Record<string, unknown> | null): ['content' | 'markdown', string] | null =>
  typeof c?.content === 'string' ? ['content', c.content]
    : typeof c?.markdown === 'string' ? ['markdown', c.markdown] : null;

export function ProposalsPage() {
  const [proposals, setProposals] = useState<Proposal[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedProposal, setSelectedProposal] = useState<Proposal | null>(null);
  const [filter, setFilter] = useState<string>('all');
  const [actionLoading, setActionLoading] = useState(false);
  // Draft text while editing a pending proposal; null = not editing.
  const [editText, setEditText] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState('');
  const [showRejectModal, setShowRejectModal] = useState(false);
  const [modalMode, setModalMode] = useState<'reject' | 'request_changes'>('reject');

  const fetchProposals = async (filterState: string) => {
    setLoading(true);
    setError(null);
    try {
      const url = filterState === 'all' ? '/api/v1/agent/proposals' : `/api/v1/agent/proposals?state=${filterState}`;
      const response = await apiFetch(url);
      if (!response.ok) throw new Error('Failed to fetch proposals');
      const data: Proposal[] = await response.json();
      setProposals(data);
      return data;
    } catch (err) {
      setError(errMsg(err, 'Failed to fetch proposals'));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchProposals(filter);
  }, [filter]);

  const handleFilterChange = (newFilter: string) => {
    setFilter(newFilter);
    setSelectedProposal(null);
  };

  const approveProposal = async (id: string) => {
    setActionLoading(true);
    try {
      const response = await apiFetch(`/api/v1/agent/proposals/${id}/approve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        const err = await response.json();
        throw new Error(err.detail || 'Failed to approve');
      }
      await fetchProposals(filter);
      setSelectedProposal(null);
    } catch (err) {
      setError(errMsg(err, 'Failed to approve'));
    } finally {
      setActionLoading(false);
    }
  };

  const rejectProposal = async (id: string) => {
    if (!rejectReason.trim()) {
      setError('Please provide a reason for rejection');
      return;
    }
    setActionLoading(true);
    try {
      const response = await apiFetch(`/api/v1/agent/proposals/${id}/reject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: rejectReason }),
      });
      if (!response.ok) {
        const err = await response.json();
        throw new Error(err.detail || 'Failed to reject');
      }
      await fetchProposals(filter);
      setSelectedProposal(null);
      setShowRejectModal(false);
      setRejectReason('');
    } catch (err) {
      setError(errMsg(err, 'Failed to reject'));
    } finally {
      setActionLoading(false);
    }
  };

  const isCodingPr = (p: Proposal) => p.type === 'coding_pr';
  // The coding run behind a coding_pr proposal, when its content carries one.
  const runIdOf = (p: Proposal) => {
    const id = p.content?.run_id;
    return typeof id === 'string' ? id : null;
  };

  // Merge the PR represented by an approved coding_pr proposal. This is the
  // explicit, deliberate act that lands the change — separate from approval.
  const mergePr = async (p: Proposal) => {
    const runId = runIdOf(p);
    if (!runId) { setError('No coding run linked to this proposal'); return; }
    setActionLoading(true);
    try {
      await mergeCodingRun(runId);
      await fetchProposals(filter);
      setSelectedProposal(null);
    } catch (err) {
      setError(errMsg(err, 'Failed to merge the PR'));
    } finally {
      setActionLoading(false);
    }
  };

  // "Request changes" drives the bounded revise loop instead of rejecting.
  const requestChanges = async (p: Proposal) => {
    const runId = runIdOf(p);
    if (!runId) { setError('No coding run linked to this proposal'); return; }
    if (!rejectReason.trim()) { setError('Please describe the changes to make'); return; }
    setActionLoading(true);
    try {
      await reviseCodingRun(runId, rejectReason);
      await fetchProposals(filter);
      setSelectedProposal(null);
      setShowRejectModal(false);
      setRejectReason('');
    } catch (err) {
      setError(errMsg(err, 'Failed to request changes'));
    } finally {
      setActionLoading(false);
    }
  };

  // "Fix two lines, then approve": store the edited text on the pending
  // proposal so approval (and the executor) uses the corrected version.
  const saveEdit = async (p: Proposal) => {
    const editable = editableText(p.content);
    if (!editable || editText === null) return;
    setActionLoading(true);
    try {
      await updateProposal(p.id, { content: { ...p.content, [editable[0]]: editText } });
      setEditText(null);
      // Reselect the fresh row so the panel shows server state.
      const list = await fetchProposals(filter);
      setSelectedProposal(list?.find((x) => x.id === p.id) ?? null);
    } catch (err) {
      setError(errMsg(err, 'Failed to save edit'));
    } finally {
      setActionLoading(false);
    }
  };

  return (
    <>
      <header className="header">
        <h1 className="header-title">Agent Proposals</h1>
        <div className="header-actions">
          <Button variant="ghost" onClick={() => fetchProposals(filter)} disabled={loading} icon={<RefreshCw size={15} strokeWidth={2.5} className={loading ? 'spin-inline' : ''} />}>
            Refresh
          </Button>
        </div>
      </header>

      <div className="content">
        {error && (
          <div className="alert alert-error" style={{ marginBottom: 16 }}>
            <X size={16} strokeWidth={2.5} />
            <span style={{ flex: 1 }}>{error}</span>
            <button onClick={() => setError(null)} aria-label="Dismiss error" style={{ background: 'none', border: 'none', cursor: 'pointer', color: 'inherit', display: 'flex' }}>
              <X size={16} strokeWidth={2.5} />
            </button>
          </div>
        )}

        <div className="proposal-filters">
          {FILTERS.map((f) => (
            <button
              key={f}
              onClick={() => handleFilterChange(f)}
              className={`header-tab ${filter === f ? 'active' : ''}`}
            >
              {f === 'all' ? 'All' : stateLabel(f)}
            </button>
          ))}
        </div>

        <div className="proposal-layout">
          {/* List */}
          <div className="proposal-list">
            {loading ? (
              <EmptyState>Loading proposals…</EmptyState>
            ) : proposals.length === 0 ? (
              <EmptyState>No proposals found</EmptyState>
            ) : (
              proposals.map((p) => (
                <div
                  key={p.id}
                  onClick={() => { setSelectedProposal(p); setEditText(null); }}
                  className={`proposal-row ${selectedProposal?.id === p.id ? 'selected' : ''}`}
                >
                  <div className="proposal-row-top">
                    <span className="proposal-type">{proposalTypeLabel(p.type, p.created_by_agent)}</span>
                    <Badge tone={stateTone(p.state)}>{stateLabel(p.state)}</Badge>
                  </div>
                  <div className="proposal-meta">{formatDate(p.created_at)}</div>
                  {p.confidence && <div className="proposal-meta" style={{ marginTop: 4 }}>Confidence: {p.confidence}</div>}
                </div>
              ))
            )}
          </div>

          {/* Detail */}
          <div style={{ flex: 2 }}>
            {selectedProposal ? (
              <div className="proposal-detail">
                <div className="proposal-detail-section">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12 }}>
                    <div>
                      <h2>{proposalTypeLabel(selectedProposal.type, selectedProposal.created_by_agent)}</h2>
                      <div className="proposal-meta" style={{ marginTop: 8 }}>Created: {formatDate(selectedProposal.created_at)}</div>
                      {selectedProposal.created_by_agent && (
                        <div className="proposal-meta">Agent: {selectedProposal.created_by_agent}</div>
                      )}
                    </div>
                    <Badge tone={stateTone(selectedProposal.state)}>{stateLabel(selectedProposal.state)}</Badge>
                  </div>
                </div>

                {selectedProposal.reasoning && (
                  <div className="proposal-detail-section">
                    <h3><Brain size={16} strokeWidth={2.5} /> Reasoning</h3>
                    <p style={{ fontSize: 13, color: 'var(--ink-soft)', lineHeight: 1.6 }}>{selectedProposal.reasoning}</p>
                  </div>
                )}

                {selectedProposal.confidence && (
                  <div className="proposal-detail-section">
                    <h3><Gauge size={16} strokeWidth={2.5} /> Confidence</h3>
                    <Badge tone={confidenceTone(selectedProposal.confidence)}>{selectedProposal.confidence}</Badge>
                  </div>
                )}

                {isCodingPr(selectedProposal) && selectedProposal.content && (() => {
                  const c = selectedProposal.content as CodingPrContent;
                  const criteria = c.criteria ?? [];
                  return (
                    <div className="proposal-detail-section">
                      <h3><GitPullRequest size={16} strokeWidth={2.5} /> Pull Request</h3>
                      <div style={{ fontSize: 13, color: 'var(--ink-soft)', display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {c.branch && <div>Branch: <span className="mono">{c.branch}</span></div>}
                        {c.pr_url && <div>PR: <a href={c.pr_url} target="_blank" rel="noreferrer">{c.pr_url}</a></div>}
                        {c.diff_summary && <div>{c.diff_summary}</div>}
                      </div>
                      {criteria.length > 0 && (
                        <div style={{ marginTop: 10, fontSize: 13 }}>
                          <div style={{ fontWeight: 600 }}>
                            Spec check: {criteria.filter((k) => k.met === true).length} of {criteria.length} criteria met
                          </div>
                          <ul style={{ margin: '4px 0 0', paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 2 }}>
                            {criteria.map((k, i) => (
                              <li key={i}>
                                {k.met === true ? '✓' : k.met === false ? '✗' : '?'} {k.text}
                                {k.note && <span style={{ color: 'var(--ink-soft)' }}> — {k.note}</span>}
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                      {c.spec_check_note && (
                        <div style={{ marginTop: 6, fontSize: 12, color: 'var(--ink-soft)' }}>{c.spec_check_note}</div>
                      )}
                      {c.diff && (
                        <pre className="proposal-pre" style={{ marginTop: 10, maxHeight: 240, overflow: 'auto' }}>{c.diff}</pre>
                      )}
                    </div>
                  );
                })()}

                {!isCodingPr(selectedProposal) && selectedProposal.content && (() => {
                  const c = selectedProposal.content;
                  const editable = editableText(c);
                  const toolCalls: { name?: string }[] = Array.isArray(c?.tool_calls) ? c.tool_calls : [];
                  // A proposal that hasn't been processed yet only carries the
                  // original request payload — there's no agent output to show.
                  const isUnprocessed = editable === null && c?.request_payload !== undefined;

                  return (
                    <div className="proposal-detail-section">
                      <h3><ClipboardList size={16} strokeWidth={2.5} /> Proposal</h3>

                      {isUnprocessed ? (
                        <div className="proposal-pre" style={{ display: 'flex', alignItems: 'center', gap: 8, color: 'var(--ink-mute)' }}>
                          <Hourglass size={14} strokeWidth={2.5} />
                          <span>Waiting for the agent to process this request. Refresh in a few seconds.</span>
                        </div>
                      ) : editable === null ? (
                        <pre className="proposal-pre">{JSON.stringify(c, null, 2)}</pre>
                      ) : editText !== null ? (
                        <textarea
                          className="proposal-pre"
                          value={editText}
                          onChange={(e) => setEditText(e.target.value)}
                          style={{ display: 'block', width: '100%', minHeight: 160, resize: 'vertical', color: 'var(--ink)' }}
                        />
                      ) : editable[0] === 'content' ? (
                        <div className="proposal-pre">{editable[1]}</div>
                      ) : (
                        <pre className="proposal-pre" style={{ whiteSpace: 'pre-wrap' }}>{editable[1]}</pre>
                      )}

                      {toolCalls.length > 0 && (
                        <div style={{ marginTop: 12 }}>
                          <div className="form-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <Wrench size={12} strokeWidth={2.5} /> Data the agent pulled
                          </div>
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                            {toolCalls.map((tc, i: number) => (
                              <span key={i} className="toolcall-chip">{tc?.name || 'tool'}()</span>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })()}

                {selectedProposal.reviewed_by && (
                  <div className="proposal-detail-section">
                    <h3><CheckCircle2 size={16} strokeWidth={2.5} /> Review</h3>
                    <div style={{ fontSize: 13, color: 'var(--ink-soft)' }}>Reviewed by: {selectedProposal.reviewed_by}</div>
                    {selectedProposal.reviewed_at && <div className="proposal-meta">{formatDate(selectedProposal.reviewed_at)}</div>}
                    <ExecutionResult result={selectedProposal.execution_result} />
                  </div>
                )}

                {selectedProposal.state === 'pending_review' && (
                  <div className="proposal-detail-section" style={{ display: 'flex', gap: 12 }}>
                    {editText !== null ? (
                      <>
                        <Button variant="primary" onClick={() => saveEdit(selectedProposal)} disabled={actionLoading || !editText.trim()} icon={<Check size={15} strokeWidth={3} />} style={{ flex: 1, justifyContent: 'center' }}>
                          Save edits
                        </Button>
                        <Button variant="secondary" onClick={() => setEditText(null)} disabled={actionLoading} icon={<X size={15} strokeWidth={3} />} style={{ flex: 1, justifyContent: 'center' }}>
                          Cancel
                        </Button>
                      </>
                    ) : (
                      <>
                        {/* A backlog draft writes its report, not this text — an Edit here would be ignored. */}
                        {editableText(selectedProposal.content) && selectedProposal.type !== 'acceptance_drafts' && (
                          <Button variant="secondary" onClick={() => setEditText(editableText(selectedProposal.content)![1])} disabled={actionLoading} icon={<Pencil size={15} strokeWidth={2.5} />} style={{ flex: 1, justifyContent: 'center' }}>
                            Edit
                          </Button>
                        )}
                        <Button variant="success" onClick={() => approveProposal(selectedProposal.id)} disabled={actionLoading} icon={<Check size={15} strokeWidth={3} />} style={{ flex: 1, justifyContent: 'center' }}>
                          Approve
                        </Button>
                        {isCodingPr(selectedProposal) ? (
                          <Button variant="secondary" onClick={() => { setModalMode('request_changes'); setShowRejectModal(true); }} disabled={actionLoading} icon={<Wrench size={15} strokeWidth={2.5} />} style={{ flex: 1, justifyContent: 'center' }}>
                            Request changes
                          </Button>
                        ) : (
                          <Button variant="danger" onClick={() => { setModalMode('reject'); setShowRejectModal(true); }} disabled={actionLoading} icon={<X size={15} strokeWidth={3} />} style={{ flex: 1, justifyContent: 'center' }}>
                            Reject
                          </Button>
                        )}
                      </>
                    )}
                  </div>
                )}

                {isCodingPr(selectedProposal) && selectedProposal.state === 'approved' && (
                  <div className="proposal-detail-section" style={{ display: 'flex', gap: 12 }}>
                    <Button variant="success" onClick={() => mergePr(selectedProposal)} disabled={actionLoading} icon={<GitMerge size={15} strokeWidth={2.5} />} style={{ flex: 1, justifyContent: 'center' }}>
                      Merge PR
                    </Button>
                  </div>
                )}
              </div>
            ) : (
              <div className="proposal-detail" style={{ padding: 60 }}>
                <EmptyState icon={<ClipboardCheck size={44} strokeWidth={1.75} />}>Select a proposal to view details</EmptyState>
              </div>
            )}
          </div>
        </div>

        {showRejectModal && selectedProposal && (() => {
          const changes = modalMode === 'request_changes';
          return (
            <Modal
              title={changes ? 'Request Changes' : 'Reject Proposal'}
              onClose={() => { setShowRejectModal(false); setRejectReason(''); }}
              footer={
                <>
                  <Button variant="secondary" onClick={() => { setShowRejectModal(false); setRejectReason(''); }}>Cancel</Button>
                  <Button
                    variant={changes ? 'primary' : 'danger'}
                    onClick={() => changes ? requestChanges(selectedProposal) : rejectProposal(selectedProposal.id)}
                    disabled={actionLoading || !rejectReason.trim()}
                  >
                    {changes ? 'Request changes' : 'Reject'}
                  </Button>
                </>
              }
            >
              <p style={{ fontSize: 13, color: 'var(--ink-soft)', marginBottom: 14 }}>
                {changes
                  ? 'Describe the changes the agent should make. It will revise the PR (bounded by the iteration cap) and re-run CI.'
                  : 'Please provide a reason for rejecting this proposal:'}
              </p>
              <textarea
                className="form-textarea"
                value={rejectReason}
                onChange={(e) => setRejectReason(e.target.value)}
                placeholder={changes ? 'e.g. Add a null check and a test for the empty case…' : 'Enter rejection reason…'}
                style={{ minHeight: 110, resize: 'vertical' }}
              />
            </Modal>
          );
        })()}
      </div>
    </>
  );
}

// What approving actually did (Webex notifications sent, tracker moves, ADO checklist, …).
function ExecutionResult({ result }: { result?: ExecutionOutcome | null }) {
  if (!result) return null;
  const list = (label: string, items?: string[]) =>
    items && items.length > 0 ? (
      <div style={{ marginTop: 6 }}>
        <strong>{label}:</strong>
        <ul style={{ margin: '4px 0 0 18px' }}>{items.map((x, i) => <li key={i}>{x}</li>)}</ul>
      </div>
    ) : null;
  return (
    <div style={{ fontSize: 13, color: 'var(--ink-soft)', marginTop: 10 }}>
      {result.rejection_reason && <div>Reason: {result.rejection_reason}</div>}
      {result.approval_reason && <div>Note: {result.approval_reason}</div>}
      {result.edited_before_approval && <div>Edited before approval by {result.edited_by}.</div>}
      {result.action === 'notify_owners' && (
        <>
          <div>Webex: notified {result.sent?.length || 0} owner(s).</div>
          {list('Notified', result.sent)}
          {list('Skipped', result.skipped)}
          {list('Failed', result.failed)}
        </>
      )}
      {result.action === 'apply_in_tracker' && (
        <>
          <div>Moved on the tracker → {result.targetSprint}: {result.moved?.length || 0} item(s).</div>
          {list('Moved', result.moved)}
        </>
      )}
      {result.action === 'write_acceptance_drafts' && (
        <>
          <div>Description + acceptance criteria written to {result.written?.length || 0} item(s).</div>
          {list('Written', result.written)}
          {list('Pushed to the tracker', result.pushed)}
          {list('Skipped', result.skipped)}
          {list('Failed', result.failed)}
        </>
      )}
      {(result.action === 'apply_in_ado' || result.action === 'apply_in_tracker') &&
        (result.items?.length ?? 0) > 0 && (
          <div style={{ marginTop: 6 }}>
            <strong>
              {result.action === 'apply_in_tracker'
                ? 'Still to move by hand:'
                : `Apply on the tracker${result.targetSprint ? ` → ${result.targetSprint}` : ''}:`}
            </strong>
            <ul style={{ margin: '4px 0 0 18px' }}>
              {(result.items || []).map((it, i: number) => (
                <li key={i}>{it.url ? <a href={it.url} target="_blank" rel="noreferrer">{it.item}</a> : it.item} {it.title}</li>
              ))}
            </ul>
          </div>
        )}
      {result.action === 'apply_in_tracker' && (
        <>
          {list('Skipped', result.skipped)}
          {list('Failed', result.failed)}
        </>
      )}
      {result.note && <div style={{ marginTop: 6 }}>{result.note}</div>}
      {result.error && <div style={{ color: 'var(--danger)' }}>Execution error: {result.error}</div>}
    </div>
  );
}
