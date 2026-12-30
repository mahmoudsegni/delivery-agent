// Thin fetch wrappers over the backend API (proxied at /api/v1 by Vite).
import type {
  AgentRun, AnalysisReport, AskMessage, AskResponse, AutopilotState, AutopilotUpdate, Brief, CodingStats,
  DecisionItem, Feature, FeatureCreate, PortfolioResponse, Proposal, RepoCreateResponse,
  RunEventsResponse, Sprint, SprintCreate, SyncResponse, StreamDetail, StreamListItem, Task, TaskCreate, TaskUpdate, TeamMember,
  MemberAbsence,
  CostByStreamResponse, DeliverySummary, FlowMetrics, GroomingSummary, IntegrationHealth, InvestmentProfileResponse, InvestmentTrendResponse, RoadmapResponse,
  LlmUsage,
  SprintBurndown, SprintDashboard, SprintForecast, TeamLoadRow, VelocityResponse, WorkforceTrend,
  SearchResults,
} from '../types';
import type { SprintDraftKind, SprintLifecycleAction } from './draftActions';

// Base URL for the backend. Empty in local dev (`npm run dev`) so paths stay
// relative ("/api/v1/...") and flow through the Vite proxy. Set at build time
// (VITE_API_BASE_URL) for the Azure DevOps extension bundle, where there is no
// proxy and the iframe must call an absolute, reachable backend URL.
export const API_BASE = import.meta.env.VITE_API_BASE_URL ?? '';

// ---- Who is using the app ----
// There is no login on the LAN deployment. Decisions (approve / reject / merge)
// must still record a person, so the app asks for a name once, remembers it in
// this browser, and sends it as X-User-Name on every request.
const USER_KEY = 'da-user-name';

export function getUserName(): string {
  try { return localStorage.getItem(USER_KEY) || ''; } catch { return ''; }
}

export function setUserName(name: string): void {
  try { localStorage.setItem(USER_KEY, name.trim()); } catch { /* private mode */ }
}

const DECISION_PATH = /\/(approve|reject|merge|revise)$/;
// Editing a pending proposal is a review act too: the name prompt applies.
const EDIT_PROPOSAL = /\/proposals\/[^/?]+$/;

function ensureUserName(): string {
  let name = getUserName();
  while (!name) {
    const entered = window.prompt('Your name (recorded on this decision):');
    if (entered === null) break; // cancelled — the server records "unknown"
    name = entered.trim();
    if (name) setUserName(name);
  }
  return name;
}

// Single fetch seam: prepends the configurable base URL and attaches the
// user's name (the one place to swap in real auth later).
export function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  const method = (init?.method || 'GET').toUpperCase();
  const isDecision = (method === 'POST' && DECISION_PATH.test(path)) || (method === 'PATCH' && EDIT_PROPOSAL.test(path));
  const name = isDecision ? ensureUserName() : getUserName();
  const headers = new Headers(init?.headers);
  if (name) headers.set('X-User-Name', encodeURIComponent(name));
  return fetch(`${API_BASE}${path}`, { ...init, headers });
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    // FastAPI validation errors arrive as detail: [{msg, loc, ...}] — surface
    // the messages, not "[object Object]".
    const { detail } = (await res.json().catch(() => ({}))) as { detail?: string | { msg?: string }[] };
    const text = typeof detail === 'string'
      ? detail
      : Array.isArray(detail)
        ? detail.map((d) => d?.msg || JSON.stringify(d)).join('; ')
        : '';
    throw new Error(text || `Request failed: ${res.status}`);
  }
  return res.json() as Promise<T>;
}

const JSON_HEADERS = { 'Content-Type': 'application/json' };

// ---- Tasks ----
// Real TFS syncs run to a few thousand rows; a 500 default silently hid the
// tail of the board. Keep this above the expected import size.
export async function listTasks(limit = 3000): Promise<Task[]> {
  const data = await json<{ tasks: Task[]; total: number }>(await apiFetch(`/api/v1/tasks?limit=${limit}`));
  return data.tasks;
}

export async function createTask(body: TaskCreate): Promise<Task> {
  return json<Task>(await apiFetch('/api/v1/tasks', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

// Provider sync. Routes through json<T> so FastAPI's detail messages (503
// off-VPN, 429 rate-limit, 502 unreachable) surface as error.message — a raw
// r.json() would not throw on those and leave the UI with no failure text.
export async function syncTasks(): Promise<SyncResponse> {
  return json<SyncResponse>(await apiFetch('/api/v1/tasks/sync', { method: 'POST', headers: JSON_HEADERS }));
}

export async function updateTask(id: string, body: TaskUpdate): Promise<Task> {
  return json<Task>(await apiFetch(`/api/v1/tasks/${id}`, { method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

// ---- Team ----
export async function listTeamMembers(): Promise<TeamMember[]> {
  const data = await json<{ members: TeamMember[]; total: number }>(await apiFetch('/api/v1/team/members'));
  return data.members;
}

export async function listAbsences(from?: string, to?: string): Promise<MemberAbsence[]> {
  const qs = new URLSearchParams();
  if (from) qs.set('from', from);
  if (to) qs.set('to', to);
  const suffix = qs.size ? `?${qs}` : '';
  const data = await json<{ absences: MemberAbsence[] }>(
    await apiFetch(`/api/v1/team/absences${suffix}`)
  );
  return data.absences;
}

export async function createAbsence(
  memberId: string,
  starts_on: string,
  ends_on: string,
  note?: string,
): Promise<MemberAbsence> {
  return json<MemberAbsence>(
    await apiFetch(`/api/v1/team/members/${memberId}/absences`, {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ starts_on, ends_on, note }),
    })
  );
}

/** Team time off (#139): one dated absence per member — a public holiday entered once. */
export async function createTeamAbsence(
  starts_on: string,
  ends_on: string,
  note?: string,
): Promise<MemberAbsence[]> {
  const data = await json<{ absences: MemberAbsence[] }>(
    await apiFetch('/api/v1/team/absences', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ starts_on, ends_on, note }),
    })
  );
  return data.absences;
}

// 204 No Content — no body to parse, so no json() wrapper here.
export async function deleteAbsence(id: string): Promise<void> {
  const res = await apiFetch(`/api/v1/team/absences/${id}`, { method: 'DELETE' });
  if (!res.ok) throw new Error(`Request failed: ${res.status}`);
}

// ---- Sprints ----
export async function getSprints(status?: string): Promise<Sprint[]> {
  const url = status ? `/api/v1/sprints?status=${status}` : '/api/v1/sprints';
  const data = await json<{ sprints: Sprint[]; total: number }>(await apiFetch(url));
  return data.sprints;
}

export async function createSprint(body: SprintCreate): Promise<Sprint> {
  return json<Sprint>(await apiFetch('/api/v1/sprints', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

// The lifecycle moves. A Board-created sprint stays "planning" until
// activate runs (a tracker's sync flips the status by dates otherwise), and only
// complete ever writes "completed" — the status the retro draft and the velocity
// history key on — and cancel abandons a sprint that never gets there.
export async function sprintLifecycle(sprintId: string, action: SprintLifecycleAction): Promise<Sprint> {
  return json<Sprint>(
    await apiFetch(`/api/v1/sprints/${sprintId}/${action}`, { method: 'POST', headers: JSON_HEADERS }),
  );
}

// PATCH / DELETE — the form's edit mode and the dashboard's Delete. Status is
// never sent: the route refuses it (activate / complete own the status).
export type SprintEdit = Pick<Sprint, 'name' | 'goal' | 'start_date' | 'end_date'>;

export async function updateSprint(sprintId: string, body: SprintEdit): Promise<Sprint> {
  return json<Sprint>(await apiFetch(`/api/v1/sprints/${sprintId}`, { method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

export async function deleteSprint(sprintId: string): Promise<void> {
  const res = await apiFetch(`/api/v1/sprints/${sprintId}`, { method: 'DELETE' });
  if (!res.ok) throw new Error(`Request failed: ${res.status}`);
}

// ---- Features ----
export async function getFeatures(streamId?: string): Promise<Feature[]> {
  const url = streamId ? `/api/v1/features?stream_id=${streamId}` : '/api/v1/features';
  const data = await json<{ features: Feature[]; total: number }>(await apiFetch(url));
  return data.features;
}

export async function createFeature(body: FeatureCreate): Promise<Feature> {
  return json<Feature>(await apiFetch('/api/v1/features', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

// ---- Proposals ----
export interface CreateProposalBody {
  type: string;
  content?: Record<string, unknown> | null;
  reasoning?: string | null;
  confidence?: string | null;
  created_by_agent?: string | null;
}

export async function createProposal(body: CreateProposalBody): Promise<{ id: string }> {
  return json<{ id: string }>(await apiFetch('/api/v1/agent/proposals', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

export async function listProposals(state?: string, limit = 200): Promise<Proposal[]> {
  const url = state
    ? `/api/v1/agent/proposals?state=${state}&limit=${limit}`
    : `/api/v1/agent/proposals?limit=${limit}`;
  return json<Proposal[]>(await apiFetch(url));
}

export async function approveProposal(id: string, reason?: string): Promise<unknown> {
  return json(await apiFetch(`/api/v1/agent/proposals/${id}/approve`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(reason ? { reason } : {}),
  }));
}

export async function rejectProposal(id: string, reason: string): Promise<unknown> {
  return json(await apiFetch(`/api/v1/agent/proposals/${id}/reject`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ reason }),
  }));
}

/** Edit a pending proposal before approving it (issue #69). */
export async function updateProposal(
  id: string, body: { content?: Record<string, unknown>; reasoning?: string },
): Promise<unknown> {
  return json(await apiFetch(`/api/v1/agent/proposals/${id}`, {
    method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify(body),
  }));
}

// ---- Agent analyses (computed server-side from the synced ADO data) ----
export type AnalysisKind = 'sprint_planning' | 'blocker_detection' | 'release_management' | 'acceptance_drafts';

export async function runAnalysis(
  kind: AnalysisKind,
  opts: { task_id?: string } = {},
): Promise<{ proposal_id: string; report: AnalysisReport }> {
  const qs = opts.task_id ? `?task_id=${encodeURIComponent(opts.task_id)}` : '';
  return json(await apiFetch(`/api/v1/agent/analysis/${kind}${qs}`, { method: 'POST' }));
}

// ---- Standup (web form; the link is shared in-app and DM'd on Webex) ----
export interface StandupMember {
  member: string;
  yesterday: string | null;
  today: string | null;
  blockers: string | null;
  responded: boolean;
}

/** One blocker the AI extracted from the answers. */
export interface StandupBlocker {
  member: string;
  issue: string;
  severity?: string;
  suggestedAction?: string;
}

/** AI summary stored on the round once analyzed. LLM output — may be sparse. */
export interface StandupSummary {
  members?: StandupMember[];
  blockers?: StandupBlocker[];
  risks?: string[];
  recommendations?: string[];
  summary?: string;
}

export interface StandupRound {
  id: string;
  status: string;
  summary?: StandupSummary | null;
  entries: { member_id: string; member_name: string | null; completed: boolean }[];
}

export async function getStandupRound(roundId: string): Promise<StandupRound> {
  return json<StandupRound>(await apiFetch(`/api/v1/standup/rounds/${roundId}`));
}

export async function submitStandup(
  roundId: string,
  body: { member_id: string; yesterday: string; today: string; blockers: string },
): Promise<{ recorded: boolean; round_complete: boolean }> {
  return json(await apiFetch(`/api/v1/standup/rounds/${roundId}/entries`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body),
  }));
}

export interface StandupTranscriptResult { drafted: string[]; unresolved: string[]; skipped: string[] }

export async function startStandupRound(): Promise<{ round_id: string; expected_count: number }> {
  // Routes through json() so a 409 ("nobody to ask") reads as its detail, not "409".
  return json(await apiFetch('/api/v1/standup/start', { method: 'POST' }));
}

export async function ingestStandupTranscript(roundId: string, text: string): Promise<StandupTranscriptResult> {
  return json(await apiFetch(`/api/v1/standup/rounds/${roundId}/transcript`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ text }),
  }));
}

// ---- Coding agent (dispatch from the authoring form) ----
export async function dispatchCodingAgent(
  taskId: string, repository?: string | null,
): Promise<{ run_id: string; status: string }> {
  return json(await apiFetch('/api/v1/coding/dispatch', {
    method: 'POST', headers: JSON_HEADERS,
    body: JSON.stringify({ task_id: taskId, repository: repository || null }),
  }));
}

export async function getCodingRepositories(): Promise<string[]> {
  const data = await json<{ repositories: string[] }>(await apiFetch('/api/v1/coding/repositories'));
  return data.repositories;
}

// Creates the repo in Azure DevOps; seed=true pushes a sample app so the agent
// has something to build on.
export async function createCodingRepository(name: string, seed = true): Promise<RepoCreateResponse> {
  return json<RepoCreateResponse>(await apiFetch('/api/v1/coding/repositories', {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ name, seed }),
  }));
}

export async function listCodingRuns(): Promise<AgentRun[]> {
  return json<AgentRun[]>(await apiFetch('/api/v1/coding/runs'));
}

export async function getCodingRun(taskId: string): Promise<AgentRun | null> {
  const res = await apiFetch(`/api/v1/coding/runs/${taskId}`);
  if (!res.ok) return null;
  return res.json();
}

export async function getRunEvents(runId: string, afterSeq = 0): Promise<RunEventsResponse> {
  return json<RunEventsResponse>(await apiFetch(`/api/v1/coding/runs/${runId}/events?after_seq=${afterSeq}`));
}

export async function mergeCodingRun(runId: string): Promise<unknown> {
  return json(await apiFetch(`/api/v1/coding/runs/${runId}/merge`, { method: 'POST', headers: JSON_HEADERS }));
}

export async function reviseCodingRun(runId: string, comment: string): Promise<unknown> {
  return json(await apiFetch(`/api/v1/coding/runs/${runId}/revise`, {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ comment }),
  }));
}

// ---- Portfolio / Streams (two-altitude views) ----
export async function getPortfolio(): Promise<PortfolioResponse> {
  return json<PortfolioResponse>(await apiFetch('/api/v1/portfolio'));
}

export async function getStreams(): Promise<StreamListItem[]> {
  return json<StreamListItem[]>(await apiFetch('/api/v1/streams'));
}

export async function getStream(id: string): Promise<StreamDetail> {
  return json<StreamDetail>(await apiFetch(`/api/v1/streams/${id}`));
}

// ---- Executive layer (Command Center / Briefs / Autopilot / Ask) ----
export async function getDecisions(): Promise<DecisionItem[]> {
  return json<DecisionItem[]>(await apiFetch('/api/v1/decisions'));
}

export async function getCodingStats(): Promise<CodingStats> {
  return json<CodingStats>(await apiFetch('/api/v1/coding/stats'));
}

export async function getAutopilot(): Promise<AutopilotState> {
  return json<AutopilotState>(await apiFetch('/api/v1/autopilot'));
}

export async function updateAutopilot(body: AutopilotUpdate): Promise<AutopilotState> {
  return json<AutopilotState>(await apiFetch('/api/v1/autopilot', {
    method: 'PUT', headers: JSON_HEADERS, body: JSON.stringify(body),
  }));
}

/** Queue one autopilot pass now (the beat runs one every AUTOPILOT_TICK_INTERVAL s). */
export async function runAutopilotTick(): Promise<{ status: string }> {
  return json<{ status: string }>(await apiFetch('/api/v1/autopilot/tick', { method: 'POST', headers: JSON_HEADERS }));
}

export async function listBriefs(limit = 30): Promise<Brief[]> {
  return json<Brief[]>(await apiFetch(`/api/v1/briefs?limit=${limit}`));
}

// Null-safe: a 404 or an empty/null body just means "no brief yet".
export async function getLatestBrief(): Promise<Brief | null> {
  const res = await apiFetch('/api/v1/briefs/latest');
  if (res.status === 404) return null;
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { detail?: string }).detail || `Request failed: ${res.status}`);
  }
  const data = await res.json().catch(() => null);
  return (data as Brief | null) ?? null;
}

export async function generateBrief(): Promise<Brief> {
  return json<Brief>(await apiFetch('/api/v1/briefs/generate', { method: 'POST', headers: JSON_HEADERS }));
}

export async function askDeliveryManager(question: string, history: AskMessage[]): Promise<AskResponse> {
  return json<AskResponse>(await apiFetch('/api/v1/agent/ask', {
    method: 'POST', headers: JSON_HEADERS, body: JSON.stringify({ question, history }),
  }));
}

// ---- Dashboards (PM + executive) ----
// Every one of these is a read-only aggregate; none mutate.

export async function getSprintDashboard(sprintId?: string | null): Promise<SprintDashboard | null> {
  const path = sprintId ? `/api/v1/dashboard/sprint/${sprintId}` : '/api/v1/dashboard/sprint/active';
  return json<SprintDashboard | null>(await apiFetch(path));
}

export async function getTeamLoad(sprintId?: string | null): Promise<TeamLoadRow[]> {
  const qs = sprintId ? `?sprint_id=${encodeURIComponent(sprintId)}` : '';
  return json<TeamLoadRow[]>(await apiFetch(`/api/v1/dashboard/team-load${qs}`));
}

export async function getVelocity(streamId?: string | null, limit = 8): Promise<VelocityResponse> {
  const qs = new URLSearchParams({ limit: String(limit) });
  if (streamId) qs.set('stream_id', streamId);
  return json<VelocityResponse>(await apiFetch(`/api/v1/dashboard/velocity?${qs}`));
}

export async function getDeliverySummary(days = 14, streamId?: string | null): Promise<DeliverySummary> {
  const qs = new URLSearchParams({ days: String(days) });
  if (streamId) qs.set('stream_id', streamId);
  return json<DeliverySummary>(await apiFetch(`/api/v1/dashboard/delivery-summary?${qs}`));
}

export async function getIntegrationHealth(): Promise<IntegrationHealth> {
  return json<IntegrationHealth>(await apiFetch('/api/v1/dashboard/integrations'));
}

export async function getGrooming(): Promise<GroomingSummary> {
  return json<GroomingSummary>(await apiFetch('/api/v1/agent/grooming'));
}

export async function getLlmUsage(days = 7): Promise<LlmUsage> {
  return json<LlmUsage>(await apiFetch(`/api/v1/dashboard/llm-usage?days=${days}`));
}

export async function getCostByStream(days?: number | null): Promise<CostByStreamResponse> {
  const qs = days ? `?days=${days}` : '';
  return json<CostByStreamResponse>(await apiFetch(`/api/v1/dashboard/cost-by-stream${qs}`));
}

export async function getInvestmentProfile(sprintId?: string | null): Promise<InvestmentProfileResponse> {
  const qs = sprintId ? `?sprint_id=${encodeURIComponent(sprintId)}` : '';
  return json<InvestmentProfileResponse>(await apiFetch(`/api/v1/dashboard/investment${qs}`));
}

export async function getInvestmentTrend(sprints = 4): Promise<InvestmentTrendResponse> {
  return json<InvestmentTrendResponse>(await apiFetch(`/api/v1/dashboard/investment/trend?sprints=${sprints}`));
}

export async function getWorkforceTrend(days = 84, bucketDays = 7): Promise<WorkforceTrend> {
  const qs = new URLSearchParams({ days: String(days), bucket_days: String(bucketDays) });
  return json<WorkforceTrend>(await apiFetch(`/api/v1/dashboard/workforce-trend?${qs}`));
}

export async function getFlowMetrics(days = 30, streamId?: string | null): Promise<FlowMetrics> {
  const qs = new URLSearchParams({ days: String(days) });
  if (streamId) qs.set('stream_id', streamId);
  return json<FlowMetrics>(await apiFetch(`/api/v1/dashboard/flow?${qs}`));
}

export async function getRoadmap(streamId?: string | null): Promise<RoadmapResponse> {
  const qs = streamId ? `?stream_id=${encodeURIComponent(streamId)}` : '';
  return json<RoadmapResponse>(await apiFetch(`/api/v1/dashboard/roadmap${qs}`));
}

// Burndown had types in the frontend but no fetcher — the component that used
// it was deleted before one was written.
export async function getBurndown(sprintId: string): Promise<SprintBurndown> {
  return json<SprintBurndown>(await apiFetch(`/api/v1/sprints/${sprintId}/burndown`));
}

export async function getForecast(sprintId: string): Promise<SprintForecast> {
  return json<SprintForecast>(await apiFetch(`/api/v1/sprints/${sprintId}/forecast`));
}

// Forces today's confidence snapshot so a PM does not wait for the 23:30 beat
// job to see the burndown move. Idempotent per (sprint, date).
export async function snapshotSprint(sprintId: string): Promise<{ snapshotted: boolean }> {
  return json<{ snapshotted: boolean }>(
    await apiFetch(`/api/v1/dashboard/sprint/${sprintId}/snapshot`, { method: 'POST' }),
  );
}

// Starts a retro / release-notes / scope-cut draft. The server's 400/409
// detail ("… is already pending review") surfaces through json()'s error path.
export async function draftSprint(sprintId: string, kind: SprintDraftKind): Promise<Proposal> {
  return json<Proposal>(
    await apiFetch(`/api/v1/sprints/${sprintId}/${kind}`, { method: 'POST', headers: JSON_HEADERS }),
  );
}

export async function search(q: string): Promise<SearchResults> {
  return json<SearchResults>(await apiFetch(`/api/v1/search?q=${encodeURIComponent(q)}`));
}
