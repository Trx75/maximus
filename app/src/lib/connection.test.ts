import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MaximusConnection, readEndpoint, type LinkStatus } from "./connection";
import { parseEvent, PROTOCOL_VERSION, type Event } from "./protocol";

const TOKEN = "a".repeat(64);

class FakeSocket {
  static readonly OPEN = 1;
  static readonly CLOSED = 3;
  static instances: FakeSocket[] = [];

  readyState = FakeSocket.OPEN;
  onopen: (() => void) | null = null;
  onclose: ((close: { code: number }) => void) | null = null;
  onmessage: ((frame: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  sent: string[] = [];

  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.readyState = FakeSocket.CLOSED;
  }

  // Test helpers.
  open(): void {
    this.onopen?.();
  }
  emit(event: unknown): void {
    this.onmessage?.({ data: JSON.stringify(event) });
  }
  drop(code = 1006): void {
    this.readyState = FakeSocket.CLOSED;
    this.onclose?.({ code });
  }
}

/** A hello from a backend that has no `launch_id` — the shape an older build sends. */
function hello(seq: number) {
  return {
    v: 1,
    seq,
    ts: "2026-10-12T00:00:00.000Z",
    type: "session.hello",
    payload: { backend_version: "0.1.0", protocol: 1, capabilities: [] },
  };
}

/** A hello that says which process drew that cursor (ADR-130). */
function helloFrom(seq: number, launchId: string) {
  const frame = hello(seq);
  return { ...frame, payload: { ...frame.payload, launch_id: launchId } };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

let statuses: LinkStatus[];
let events: Event[];
let fetchCalls: { url: string; init?: RequestInit }[];
let fetchImpl: typeof fetch;

beforeEach(() => {
  FakeSocket.instances = [];
  statuses = [];
  events = [];
  fetchCalls = [];
  // scripts/dev.ps1 writes app/.env.local, and Vitest loads .env files like Vite does.
  // Inheriting it would make "the shell has not injected an endpoint yet" untestable —
  // readEndpoint() would quietly succeed from the environment instead.
  vi.stubEnv("VITE_MAXIMUS_PORT", "");
  vi.stubEnv("VITE_MAXIMUS_TOKEN", "");
  (globalThis as { window?: unknown }).window = { __MAXIMUS__: { port: 59999, token: TOKEN } };
  (globalThis as { WebSocket?: unknown }).WebSocket = FakeSocket;
  fetchImpl = vi.fn(async (url: string | URL, init?: RequestInit) => {
    fetchCalls.push({ url: String(url), init });
    return {
      ok: true,
      status: 200,
      json: async () => ({ ticket: "ticket-1", expires_in_s: 10 }),
    } as Response;
  }) as unknown as typeof fetch;
});

afterEach(() => {
  delete (globalThis as { window?: unknown }).window;
  vi.unstubAllEnvs();
});

function connect(options: Partial<ConstructorParameters<typeof MaximusConnection>[0]> = {}) {
  return new MaximusConnection({
    onEvent: (event) => events.push(event),
    onStatus: (status) => statuses.push(status),
    webSocketFactory: (url) => new FakeSocket(url) as unknown as WebSocket,
    fetchFn: fetchImpl,
    maxBackoffMs: 20,
    ...options,
  });
}

describe("session handshake", () => {
  it("exchanges the token for a ticket and never puts the token in the URL", async () => {
    const client = connect();
    client.start();
    await tick();

    expect(fetchCalls[0].url).toBe("http://127.0.0.1:59999/api/session");
    expect((fetchCalls[0].init?.headers as Record<string, string>).Authorization).toBe(
      `Bearer ${TOKEN}`,
    );

    const url = FakeSocket.instances[0].url;
    expect(url).toContain("ticket=ticket-1");
    expect(url).not.toContain(TOKEN);

    client.stop();
  });

  it("reads the endpoint from the injected global", () => {
    expect(readEndpoint()).toEqual({ port: 59999, token: TOKEN });
  });

  it("falls back to the dev-server environment when nothing is injected", () => {
    delete (globalThis as { window?: unknown }).window;
    vi.stubEnv("VITE_MAXIMUS_PORT", "5180");
    vi.stubEnv("VITE_MAXIMUS_TOKEN", TOKEN);
    expect(readEndpoint()).toEqual({ port: 5180, token: TOKEN });
  });

  it("ignores an environment that names a port but no token", () => {
    delete (globalThis as { window?: unknown }).window;
    vi.stubEnv("VITE_MAXIMUS_PORT", "5180");
    expect(readEndpoint()).toBeNull();
  });

  it("stops retrying when the backend rejects the token", async () => {
    fetchImpl = vi.fn(async (url: string | URL, init?: RequestInit) => {
      fetchCalls.push({ url: String(url), init });
      return { ok: false, status: 401, json: async () => ({}) } as Response;
    }) as unknown as typeof fetch;
    const client = connect();
    client.start();
    await tick();
    await tick();

    expect(statuses.at(-1)?.state).toBe("unauthenticated");
    expect(fetchCalls).toHaveLength(1);
    expect(FakeSocket.instances).toHaveLength(0);
    client.stop();
  });

  it("names the origin the backend refused, instead of blaming the token", async () => {
    fetchImpl = vi.fn(async (url: string | URL, init?: RequestInit) => {
      fetchCalls.push({ url: String(url), init });
      return {
        ok: false,
        status: 403,
        json: async () => ({
          error: "origin_not_allowed",
          origin: "http://127.0.0.1:5180",
          hint: "start the backend with --allow-origin http://127.0.0.1:5180",
        }),
      } as Response;
    }) as unknown as typeof fetch;
    const client = connect();
    client.start();
    await tick();
    await tick();

    expect(statuses.at(-1)?.state).toBe("unauthenticated");
    expect(statuses.at(-1)?.detail).toContain("--allow-origin");
    expect(fetchCalls).toHaveLength(1);
    client.stop();
  });

  it("does not open a socket if it was stopped mid-exchange", async () => {
    // StrictMode mounts the tree twice in development: the first client is stopped while
    // its ticket exchange is still in flight. Opening a socket afterwards would leave two
    // live connections, and every event would reach the reducer twice.
    let release: ((response: Response) => void) | undefined;
    fetchImpl = vi.fn(
      () => new Promise<Response>((resolve) => (release = resolve)) as unknown as Promise<Response>,
    ) as unknown as typeof fetch;

    const client = connect();
    client.start();
    await tick();
    client.stop();

    release?.({ ok: true, status: 200, json: async () => ({ ticket: "late-ticket" }) } as Response);
    await tick();
    await tick();

    expect(FakeSocket.instances).toHaveLength(0);
  });

  it("waits quietly when the shell has not injected an endpoint yet", async () => {
    delete (globalThis as { window?: unknown }).window;
    const client = connect();
    client.start();
    await tick();

    expect(statuses.at(-1)).toMatchObject({
      state: "connecting",
      detail: "waiting for the backend endpoint",
    });
    expect(fetchCalls).toHaveLength(0);

    // The endpoint arriving late must be picked up by the next attempt.
    (globalThis as { window?: unknown }).window = { __MAXIMUS__: { port: 59999, token: TOKEN } };
    await new Promise((resolve) => setTimeout(resolve, 40));
    expect(FakeSocket.instances.length).toBeGreaterThan(0);

    client.stop();
  });
});

describe("streaming and recovery", () => {
  it("delivers events and tracks sequence numbers", async () => {
    const client = connect();
    client.start();
    await tick();

    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(hello(4));
    socket.emit({ v: 1, seq: 5, ts: "x", type: "token.delta", turn_id: "t_1", payload: { text: "hi" } });
    socket.emit({ v: 1, seq: 6, ts: "x", type: "not.a.real.event", payload: {} });

    expect(statuses.at(-1)?.state).toBe("open");
    expect(events.map((e) => e.type)).toEqual(["session.hello", "token.delta"]);

    // A reconnect must ask for everything after the last event we actually saw.
    socket.drop();
    await new Promise((resolve) => setTimeout(resolve, 40)); // backoff is capped at 20 ms here
    expect(FakeSocket.instances[1].url).toContain("resume_from=6");

    client.stop();
  });

  it("asks a fresh page's first socket for no replay at all", async () => {
    // The `conversation.transcript` frame that follows the hello *is* a new page's history. Asking
    // from 0 instead asked the bus for its whole buffer — an hour of turns at `perf.status`'s rate —
    // on top of the rows that transcript had just painted, and the reducer appended every one of
    // them a second time. Reload the window and the conversation came back doubled.
    const client = connect();
    client.start();
    await tick();

    expect(FakeSocket.instances[0].url).toContain("resume_from=-1");
    client.stop();
  });

  it("takes the cursor from a restarted backend's hello rather than keeping its own", async () => {
    // A window outlives the process it was pointed at — the settings restart is one way, a dev
    // reload another. The new bus counts from 1 again, so the number this page is holding sits past
    // everything that process has ever numbered; asking for frames after it answers with an empty
    // replay, and the answer the page reconnected to catch up on is never delivered. A hello is the
    // other process speaking, so its cursor is the only one that may replace this page's.
    const client = connect();
    client.start();
    await tick();

    const first = FakeSocket.instances[0];
    first.open();
    first.emit(hello(9));
    first.emit({
      v: 1,
      seq: 9,
      ts: "x",
      type: "token.delta",
      turn_id: "t_1",
      payload: { text: "hi" },
    });
    first.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    const second = FakeSocket.instances[1];
    expect(second.url).toContain("resume_from=9");
    second.open();
    second.emit(hello(2)); // a different process, counting from 1
    second.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    expect(FakeSocket.instances[2].url).toContain("resume_from=2");
    client.stop();
  });

  it("names the process its cursor came from when it reconnects", async () => {
    // Every `seq` is a position in one process's counter, so a bare number on a reconnect is a claim
    // the backend cannot check: 900 drawn by a dead process and 900 drawn by this one are the same
    // digits, and the bus answers both with "nothing missing". The hello names the process that owns
    // its numbers, and a reconnect hands that name back with the cursor it came with (ADR-130).
    const client = connect();
    client.start();
    await tick();

    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(helloFrom(4, "proc-one"));
    socket.emit({
      v: 1,
      seq: 5,
      ts: "x",
      type: "token.delta",
      turn_id: "t_1",
      payload: { text: "hi" },
    });
    socket.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    const url = FakeSocket.instances[1].url;
    expect(url).toContain("resume_from=5");
    expect(url).toContain("resume_launch=proc-one");
    client.stop();
  });

  it("names no process on a page's first socket", async () => {
    // A page cannot know the id of the process it is about to reach — finding that out is what the
    // socket is for — and that socket asks for no replay, so there is no cursor to qualify.
    const client = connect();
    client.start();
    await tick();

    expect(FakeSocket.instances[0].url).toContain("resume_from=-1");
    expect(FakeSocket.instances[0].url).not.toContain("resume_launch");
    client.stop();
  });

  it("sends no process name to a backend that never named itself", async () => {
    // Compatibility runs both ways. An older hello has no `launch_id`; a page that sent something
    // anyway would be handing that backend a field it has no rule for, and the only value it could
    // invent would read as a foreign process.
    const client = connect();
    client.start();
    await tick();

    const socket = FakeSocket.instances[0];
    socket.open();
    socket.emit(hello(4));
    socket.emit({
      v: 1,
      seq: 5,
      ts: "x",
      type: "token.delta",
      turn_id: "t_1",
      payload: { text: "hi" },
    });
    socket.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    const url = FakeSocket.instances[1].url;
    expect(url).toContain("resume_from=5");
    expect(url).not.toContain("resume_launch");
    client.stop();
  });

  it("replaces the process name together with the cursor, never after it", async () => {
    // The two have to move as one. A page that took the new cursor while keeping the old name would
    // tell the process on the other end that its own numbers belong to somebody else, and every
    // reconnect after that would be answered with no replay at all — the silence this change adds,
    // aimed at the wrong window.
    const client = connect();
    client.start();
    await tick();

    const first = FakeSocket.instances[0];
    first.open();
    first.emit(helloFrom(9, "proc-one"));
    first.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    const second = FakeSocket.instances[1];
    expect(second.url).toContain("resume_launch=proc-one");
    second.open();
    second.emit(helloFrom(2, "proc-two")); // a different process, counting from 1
    second.drop();
    await new Promise((resolve) => setTimeout(resolve, 40));

    const third = FakeSocket.instances[2];
    expect(third.url).toContain("resume_from=2");
    expect(third.url).toContain("resume_launch=proc-two");
    client.stop();
  });

  it("ignores a malformed frame without tearing the link down", async () => {
    const client = connect();
    client.start();
    await tick();

    const socket = FakeSocket.instances[0];
    socket.open();
    socket.onmessage?.({ data: "{ not json" });

    expect(events).toHaveLength(0);
    expect(statuses.at(-1)?.state).toBe("open");
    client.stop();
  });

  it("retries a dead backend with a fresh ticket each time", async () => {
    const client = connect();
    client.start();
    await tick();
    FakeSocket.instances[0].drop();
    await new Promise((resolve) => setTimeout(resolve, 60));

    expect(fetchCalls.length).toBeGreaterThanOrEqual(2);
    expect(statuses.some((s) => s.state === "retrying")).toBe(true);
    client.stop();
  });

  it("refuses to send while the socket is not open", async () => {
    const client = connect();
    expect(client.send({ type: "turn.submit", text: "early" })).toBe(false);
    client.start();
    await tick();

    const socket = FakeSocket.instances[0];
    socket.open();
    expect(client.send({ type: "turn.submit", text: "hello" })).toBe(true);
    expect(JSON.parse(socket.sent[0])).toEqual({ type: "turn.submit", text: "hello" });
    client.stop();
  });
});

describe("parseEvent admits only frames of the protocol this build speaks", () => {
  // (D3, 2026-11-12 audit) The parser checked type, seq and payload but never the `v` every
  // backend frame carries, so the day the wire bumps to v=2 a v=2 frame whose payload shape
  // has quietly moved would be fed to the v=1 reducer as if it were home. The whole point of
  // pinning a version on the wire is that someone refuses on mismatch; this is that someone
  // on the client side. One version is live today, so the refusal is cheap and honest — it
  // refuses what nobody has shipped, not what anybody is running.
  const frame = {
    v: PROTOCOL_VERSION,
    seq: 7,
    ts: "x",
    type: "token.delta",
    turn_id: "t_v",
    payload: { text: "hi" },
  };

  it("accepts a frame of the version this build speaks", () => {
    expect(parseEvent(frame)?.type).toBe("token.delta");
  });

  it("refuses a frame that names a different protocol version", () => {
    expect(parseEvent({ ...frame, v: PROTOCOL_VERSION + 1 })).toBeNull();
    expect(parseEvent({ ...frame, v: "1" })).toBeNull(); // the number, not its string costume
  });

  it("refuses a frame that names no version at all", () => {
    const { v: _v, ...noV } = frame;
    expect(parseEvent(noV)).toBeNull();
  });
});
