// The fetch seam, over stubbed globals (node has no fetch / localStorage /
// window): the name header's encoding, which paths prompt for a name, FastAPI's
// detail reaching Error.message, and the null-safe brief read (issue #215).
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { apiFetch, getUserName, setUserName, listTasks, listAbsences, getLatestBrief } from './api';

type NameStorage = Pick<Storage, 'getItem' | 'setItem'>;
const memory = (): NameStorage => {                    // a Map behind the two methods
  const m = new Map<string, string>();
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => { m.set(k, v); } };
};
const reply = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;
let prompt: ReturnType<typeof vi.fn<(message?: string) => string | null>>;
/** The last fetch's url and the Headers the seam built. */
const sent = (): { url: string; headers: Headers } => {
  const [url, init] = fetchMock.mock.calls.at(-1)!;
  return { url: String(url), headers: new Headers(init?.headers) };
};

beforeEach(() => {
  vi.stubGlobal('localStorage', memory());
  prompt = vi.fn<(message?: string) => string | null>();
  vi.stubGlobal('window', { prompt });
  fetchMock = vi.fn<typeof fetch>();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('the name in localStorage', () => {
  it('is stored trimmed', () => {
    setUserName('  Sarah Chen  ');
    expect(getUserName()).toBe('Sarah Chen');
  });

  it('reads as empty when nothing was stored', () => {
    expect(getUserName()).toBe('');
  });

  it('a throwing storage (private mode) reads as empty and the set is a no-op', () => {
    const denied = (): never => { throw new Error('SecurityError'); };
    vi.stubGlobal('localStorage', { getItem: denied, setItem: denied } satisfies NameStorage);
    expect(() => setUserName('Sarah Chen')).not.toThrow();
    expect(getUserName()).toBe('');
  });
});

describe('apiFetch — who is asking', () => {
  it('a read with no stored name sends no prompt and no header', async () => {
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/tasks');
    expect(prompt).not.toHaveBeenCalled();
    expect(sent().headers.has('X-User-Name')).toBe(false);
  });

  it("a read with a stored name carries it percent-encoded ('Mahmoud%20Segni')", async () => {
    setUserName('Mahmoud Segni');
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/tasks');
    expect(prompt).not.toHaveBeenCalled();
    expect(sent().headers.get('X-User-Name')).toBe('Mahmoud%20Segni');
  });

  it.each(['approve', 'reject', 'merge', 'revise'])('POST …/%s with no name prompts once, stores it and sends it', async (verb) => {
    prompt.mockReturnValueOnce('Sarah Chen');
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch(`/api/v1/proposals/42/${verb}`, { method: 'POST' });
    expect(prompt).toHaveBeenCalledTimes(1);
    expect(getUserName()).toBe('Sarah Chen');
    expect(sent().headers.get('X-User-Name')).toBe('Sarah%20Chen');
  });

  it('a cancelled prompt sends no header, does not loop, and the request still goes', async () => {
    prompt.mockReturnValueOnce(null);
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/proposals/42/approve', { method: 'POST' });
    expect(prompt).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(sent().headers.has('X-User-Name')).toBe(false);
  });

  it('a whitespace-only answer is asked again; the next trimmed answer is stored', async () => {
    prompt.mockReturnValueOnce('   ').mockReturnValueOnce('  Dev  ');
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/proposals/42/approve', { method: 'POST' });
    expect(prompt).toHaveBeenCalledTimes(2);
    expect(getUserName()).toBe('Dev');
    expect(sent().headers.get('X-User-Name')).toBe('Dev');
  });

  it('PATCH on a task never prompts; PATCH on a proposal does', async () => {
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/tasks/42', { method: 'PATCH' });
    expect(prompt).not.toHaveBeenCalled();
    prompt.mockReturnValue('Editor');
    await apiFetch('/api/v1/proposals/42', { method: 'PATCH' });
    expect(prompt).toHaveBeenCalledTimes(1);
  });

  it('POST to a non-decision route never prompts; GET on a decision path is a read', async () => {
    fetchMock.mockImplementation(() => Promise.resolve(reply({})));
    await apiFetch('/api/v1/tasks/sync', { method: 'POST' });
    await apiFetch('/api/v1/proposals/42/approve');
    expect(prompt).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("the method matches case-insensitively ('post' prompts too)", async () => {
    prompt.mockReturnValueOnce('Sarah Chen');
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/proposals/42/approve', { method: 'post' });
    expect(prompt).toHaveBeenCalledTimes(1);
  });

  it("keeps the caller's Content-Type beside the name", async () => {
    setUserName('Sarah Chen');
    fetchMock.mockResolvedValue(reply({}));
    await apiFetch('/api/v1/proposals/42/approve', { method: 'POST', headers: { 'Content-Type': 'application/json' } });
    expect(sent().headers.get('Content-Type')).toBe('application/json');
    expect(sent().headers.get('X-User-Name')).toBe('Sarah%20Chen');
  });

  it('prepends API_BASE, read once at module load from VITE_API_BASE_URL', async () => {
    fetchMock.mockImplementation(() => Promise.resolve(reply({ tasks: [], total: 0 })));
    await listTasks();
    expect(sent().url).toBe('/api/v1/tasks?limit=3000');
    vi.stubEnv('VITE_API_BASE_URL', 'https://api.example.com');
    vi.resetModules();
    const mod = await import('./api');
    await mod.listTasks(5);
    expect(sent().url).toBe('https://api.example.com/api/v1/tasks?limit=5');
  });
});

describe('json<T> — FastAPI errors reach Error.message', () => {
  it('a 2xx returns the parsed body', async () => {
    fetchMock.mockResolvedValue(reply({ tasks: [{ id: 't1' }], total: 1 }));
    expect(await listTasks()).toEqual([{ id: 't1' }]);
  });

  it('a string detail is the message', async () => {
    fetchMock.mockResolvedValue(reply({ detail: 'Sprint not found' }, 404));
    await expect(listTasks()).rejects.toThrow('Sprint not found');
  });

  it("a validation list joins on its msgs; a msg-less entry is its JSON", async () => {
    fetchMock.mockResolvedValue(reply({ detail: [{ msg: 'Field required' }, { loc: ['body', 'x'] }] }, 422));
    await expect(listTasks()).rejects.toThrow('Field required; {"loc":["body","x"]}');
  });

  it.each<[string, Response, string]>([
    ['a non-JSON body', new Response('Bad Gateway', { status: 503 }), 'Request failed: 503'],
    ['an empty object', reply({}, 500), 'Request failed: 500'],
    ['a detail that is neither a string nor a list', reply({ detail: 42 }, 400), 'Request failed: 400'],
  ])('%s falls back to the status', async (_label, res, message) => {
    fetchMock.mockResolvedValue(res);
    await expect(listTasks()).rejects.toThrow(message);
  });
});

describe('getLatestBrief — null-safe', () => {
  it('a 404 is null, not a throw', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 404 }));
    expect(await getLatestBrief()).toBeNull();
  });

  it('a 200 with a null body — or a non-JSON one — is null', async () => {
    fetchMock.mockResolvedValueOnce(reply(null)).mockResolvedValueOnce(new Response('not json'));
    expect(await getLatestBrief()).toBeNull();
    expect(await getLatestBrief()).toBeNull();
  });

  it('a 200 with a brief is the brief', async () => {
    const brief = { id: 'b1', headline: 'A quiet start to the year' };
    fetchMock.mockResolvedValue(reply(brief));
    expect(await getLatestBrief()).toEqual(brief);
  });

  it('a non-404 error throws its detail — or the status', async () => {
    fetchMock
      .mockResolvedValueOnce(reply({ detail: 'Briefs are off' }, 503))
      .mockResolvedValueOnce(new Response('Bad Gateway', { status: 502 }));
    await expect(getLatestBrief()).rejects.toThrow('Briefs are off');
    await expect(getLatestBrief()).rejects.toThrow('Request failed: 502');
  });
});

describe('listAbsences — the query string', () => {
  it('no bounds asks for the plain path', async () => {
    fetchMock.mockResolvedValue(reply({ absences: [] }));
    await listAbsences();
    expect(sent().url).toBe('/api/v1/team/absences');
  });

  it('a from asks ?from=', async () => {
    fetchMock.mockResolvedValue(reply({ absences: [] }));
    await listAbsences('2026-01-01');
    expect(sent().url).toBe('/api/v1/team/absences?from=2026-01-01');
  });

  it('both bounds ask ?from=&to=', async () => {
    fetchMock.mockResolvedValue(reply({ absences: [] }));
    await listAbsences('2026-01-01', '2026-01-05');
    expect(sent().url).toBe('/api/v1/team/absences?from=2026-01-01&to=2026-01-05');
  });
});
