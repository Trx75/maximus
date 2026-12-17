/**
 * WebSocket client for the Maximus backend.
 *
 * Handshake (ADR-009): the per-launch token is presented once in an Authorization
 * header, and the socket is opened with a single-use ticket that expires in ~10 s.
 * The token therefore never appears in a URL, and a leaked ticket is worthless.
 *
 * Reconnects carry `resume_from=<last seq>` so the backend replays whatever the drop
 * lost; a gap would otherwise silently eat a streamed answer. That number is only a position in
 * one process's sequence, so a reconnect also carries `resume_launch=<that process's id>` — the id
 * its `session.hello` gave it. Without it the backend cannot tell a cursor from a dead process
 * from a position in its own count, and answers both with "nothing missing" (ADR-130).
 */

import { parseEvent, type Command, type Event } from "./protocol";

export interface Endpoint {
  port: number;
  token: string;
}

export type LinkState =
  | "connecting"
  | "open"
  | "retrying"
  | "unauthenticated"
  | "backend_down"
  | "closed";

export interface LinkStatus {
  state: LinkState;
  detail?: string;
  attempts: number;
}

declare global {
  interface Window {
    /** Injected by the Tauri shell once the sidecar reports its port — never via URL. */
    __MAXIMUS__?: Endpoint;
    /** Set instead when the shell could not start the backend at all. */
    __MAXIMUS_ERROR__?: string;
  }
}

export function readEndpoint(): Endpoint | null {
  const injected = typeof window === "undefined" ? undefined : window.__MAXIMUS__;
  if (injected?.port && injected?.token) return injected;

  const port = Number(import.meta.env.VITE_MAXIMUS_PORT);
  const token = import.meta.env.VITE_MAXIMUS_TOKEN;
  if (Number.isInteger(port) && port > 0 && typeof token === "string" && token.length >= 32) {
    return { port, token };
  }
  return null;
}

export interface ConnectionOptions {
  onEvent: (event: Event) => void;
  onStatus: (status: LinkStatus) => void;
  /** Injectable for tests. */
  webSocketFactory?: (url: string) => WebSocket;
  fetchFn?: typeof fetch;
  maxBackoffMs?: number;
}

export class MaximusConnection {
  private socket: WebSocket | null = null;
  private lastSeq = 0;
  /** Whether a socket on this page has been welcomed yet — see `connect`'s `resume_from`. */
  private helloSeen = false;
  /**
   * Which process drew `lastSeq`, taken from that process's own hello. Sent back as `resume_launch`
   * so a reconnect says which sequence its cursor belongs to rather than leaving the backend to
   * guess from the digits. Empty when the backend behind this page never named itself — an older
   * build — in which case nothing is sent and that backend answers as it always did.
   */
  private resumeLaunch = "";
  private attempts = 0;
  private closed = false;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly backoffCapMs: number;
  private readonly openSocket: (url: string) => WebSocket;
  private readonly http: typeof fetch;

  constructor(private readonly opts: ConnectionOptions) {
    this.backoffCapMs = opts.maxBackoffMs ?? 5_000;
    this.openSocket = opts.webSocketFactory ?? ((url) => new WebSocket(url));
    this.http = opts.fetchFn ?? ((...args) => fetch(...args));
  }

  start(): void {
    this.closed = false;
    void this.connect();
  }

  stop(): void {
    this.closed = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    this.socket?.close();
    this.socket = null;
  }

  send(command: Command): boolean {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return false;
    this.socket.send(JSON.stringify(command));
    return true;
  }

  /**
   * Hand one file's bytes to the backend and take back the id of the copy it wrote (ADR-066).
   *
   * This is the only place on the page that presents the per-launch token to an endpoint other
   * than `/api/session`, and it presents it the same way: an Authorization header, never a URL.
   * A ticket would be wrong here — a ticket is a socket's credential and it is single-use, so
   * spending one on an upload would break the reconnect that follows.
   *
   * What comes back is an id, a display name, a size and a type. Not a path: the copy lives in the
   * backend's own attachments directory, and this page is granted no file APIs, so a path here
   * would be information nobody could use and somebody could mistake for a location of their own.
   */
  async uploadAttachment(file: File): Promise<UploadedAttachment> {
    const endpoint = readEndpoint();
    if (!endpoint) throw new AttachmentUploadError("the backend endpoint is not known yet");
    const body = JSON.stringify({
      name: file.name,
      data: await fileToBase64(file),
      media_type: file.type,
    });
    const response = await this.http(`http://127.0.0.1:${endpoint.port}/api/attachments`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${endpoint.token}`,
        "Content-Type": "application/json",
      },
      body,
    });
    const parsed = (await response.json().catch(() => null)) as AttachmentReply | null;
    if (!response.ok || typeof parsed?.id !== "string") {
      // The backend's own sentence when it has one: "the file is 9,300,000 bytes and the limit is
      // 4,194,304" is worth more to the person than "upload failed". Checked for type and not
      // trusted, because a request the contract rejects answers with a *list* of field complaints
      // under the same key, and a list painted into a chip reads as "[object Object]".
      const sentence = typeof parsed?.detail === "string" ? parsed.detail : "";
      throw new AttachmentUploadError(
        sentence || `the backend refused the file (HTTP ${response.status})`,
      );
    }
    return {
      id: parsed.id,
      name: typeof parsed.name === "string" ? parsed.name : file.name,
      bytes: typeof parsed.bytes === "number" ? parsed.bytes : file.size,
      media_type: typeof parsed.media_type === "string" ? parsed.media_type : file.type,
    };
  }

  private async connect(): Promise<void> {
    if (this.closed) return;
    const endpoint = readEndpoint();
    if (!endpoint) {
      // Under Tauri the endpoint is injected asynchronously, so "not yet" is the normal
      // first state, not a failure. Keep looking quietly.
      const reason = typeof window === "undefined" ? undefined : window.__MAXIMUS_ERROR__;
      this.emit({
        state: "connecting",
        detail: reason ?? "waiting for the backend endpoint",
        attempts: this.attempts,
      });
      this.scheduleRetry();
      return;
    }

    this.attempts += 1;
    this.emit({
      state: this.attempts === 1 ? "connecting" : "retrying",
      attempts: this.attempts,
    });

    let ticket: string;
    try {
      ticket = await this.exchangeTicket(endpoint);
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      if (error instanceof UnauthenticatedError || error instanceof OriginNotAllowedError) {
        // A wrong token, or an origin the backend was never told to admit, will stay
        // wrong on the next attempt. Say so instead of hammering the port.
        this.emit({ state: "unauthenticated", detail, attempts: this.attempts });
        return;
      }
      this.emit({ state: "backend_down", detail, attempts: this.attempts });
      this.scheduleRetry();
      return;
    }

    // stop() can land while the exchange is in flight — React's StrictMode mounts the
    // tree twice in development, and a socket opened after stop() is a second live
    // connection: every event then arrives twice, doubling streamed text.
    if (this.closed) return;

    // A page that has not been welcomed yet has nothing of its own to catch up on, and it is not
    // given a replay to catch up with: the `conversation.transcript` frame that follows the hello
    // *is* its history. Asking from 0 instead asked the bus for its whole buffer — an hour of
    // turns at `perf.status`'s rate — on top of the rows that transcript had just painted, and the
    // reducer appended every one of them a second time. Reload the window and the conversation
    // came back doubled. A negative `resume_from` is the backend's own "no replay" (bus.subscribe).
    const resumeFrom = this.helloSeen ? this.lastSeq : -1;
    // Only sent when there is a cursor to qualify. A page cannot know the id of the process it is
    // about to reach — that is exactly what it has to ask for a socket to find out — so it declares
    // the id of the one it *got* the cursor from, and the backend compares.
    const resumeLaunch =
      this.helloSeen && this.resumeLaunch
        ? `&resume_launch=${encodeURIComponent(this.resumeLaunch)}`
        : "";
    const base = `ws://127.0.0.1:${endpoint.port}/ws?ticket=${encodeURIComponent(ticket)}`;
    const url = `${base}&resume_from=${resumeFrom}${resumeLaunch}`;
    let socket: WebSocket;
    try {
      socket = this.openSocket(url);
    } catch (error) {
      this.emit({
        state: "backend_down",
        detail: error instanceof Error ? error.message : String(error),
        attempts: this.attempts,
      });
      this.scheduleRetry();
      return;
    }
    this.socket = socket;

    socket.onopen = () => {
      this.attempts = 0;
      this.emit({ state: "open", attempts: 0 });
    };

    socket.onmessage = (frame) => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(String(frame.data));
      } catch {
        return; // A frame we cannot read is not worth tearing the link down over.
      }
      // Advance the cursor on any numbered frame, including one from a newer backend
      // that this build does not understand: "I have seen everything up to N" has to
      // mean the frames we ignored too, or a reconnect would ask for them again.
      const body = parsed as { seq?: unknown; type?: unknown; payload?: unknown } | null;
      const seq = body?.seq;
      if (body?.type === "session.hello" && typeof seq === "number") {
        // A hello is not a frame to catch up on: its `seq` is the bus cursor at the moment this
        // socket connected, and the replay that follows it covers everything up to that number.
        // So it is the cursor of *the process on the other end*, taken from that process, and it
        // is the only thing that can replace a number this page carried from a process that no
        // longer exists. Holding the old high-water mark across a relaunch asks the new bus for
        // frames beyond everything it has ever counted, it answers with an empty replay, and the
        // answer this page reconnects to catch up on is never delivered — a bubble that stops
        // mid-sentence and keeps its caret.
        this.lastSeq = seq;
        this.helloSeen = true;
        // Read from the raw frame rather than the parsed event: the cursor bookkeeping above runs
        // before `parseEvent`, and a backend this build cannot fully parse still owns these numbers.
        const hello = body.payload as { launch_id?: unknown } | null | undefined;
        this.resumeLaunch = typeof hello?.launch_id === "string" ? hello.launch_id : "";
      } else if (typeof seq === "number" && seq > this.lastSeq) {
        this.lastSeq = seq;
      }

      const event = parseEvent(parsed);
      if (!event) return;
      this.opts.onEvent(event);
    };

    socket.onclose = (close) => {
      if (this.closed) return;
      this.socket = null;
      // 1008 is the backend refusing an invalid/expired ticket: get a fresh one now.
      this.emit({
        state: "retrying",
        detail: `socket closed (${close.code})`,
        attempts: this.attempts,
      });
      this.scheduleRetry();
    };

    socket.onerror = () => {
      /* onclose always follows; the retry lives there. */
    };
  }

  private async exchangeTicket(endpoint: Endpoint): Promise<string> {
    const response = await this.http(`http://127.0.0.1:${endpoint.port}/api/session`, {
      method: "POST",
      headers: { Authorization: `Bearer ${endpoint.token}` },
    });
    if (response.status === 401 || response.status === 403) {
      // A 403 carrying this marker means the backend is up but does not admit this page's
      // origin (ADR-014). That is a launcher problem, not a token problem, and the two
      // need different words: one says "restart with scripts/dev.ps1", the other
      // "the token is wrong".
      const refusal = await readJson(response);
      if (refusal?.error === "origin_not_allowed") {
        throw new OriginNotAllowedError(
          refusal.hint ?? `the backend does not allow this page's origin (${refusal.origin ?? "?"})`,
        );
      }
      throw new UnauthenticatedError(`backend rejected the session token (HTTP ${response.status})`);
    }
    if (!response.ok) {
      throw new Error(`session exchange failed (HTTP ${response.status})`);
    }
    const body = (await response.json()) as { ticket?: string };
    if (!body.ticket) throw new Error("session exchange returned no ticket");
    return body.ticket;
  }

  private scheduleRetry(): void {
    if (this.closed || this.retryTimer) return;
    const delay = Math.min(this.backoffCapMs, 250 * 2 ** Math.min(this.attempts, 5));
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      void this.connect();
    }, delay);
  }

  private emit(status: LinkStatus): void {
    this.opts.onStatus(status);
  }
}

class UnauthenticatedError extends Error {}
class OriginNotAllowedError extends Error {}

/** Why an upload did not happen, in words meant for the person who picked the file. */
export class AttachmentUploadError extends Error {}

/** What `POST /api/attachments` answers with, and what the composer keeps for its chip. */
export interface UploadedAttachment {
  id: string;
  name: string;
  bytes: number;
  media_type: string;
}

/** The reply body, which is either that or a refusal — read as one shape and narrowed by field. */
type AttachmentReply = Partial<UploadedAttachment> & Refusal;

/**
 * A file as base64, in chunks.
 *
 * `String.fromCharCode(...bytes)` over a whole file would blow the argument limit somewhere around
 * a hundred kilobytes, so the bytes are walked in 32 KiB pieces — the same reason a 4 MB upload is
 * not turned into one giant string concatenation. The `data:` prefix from `FileReader` is not used
 * because it would mean parsing a URL to get bytes that were never in a URL.
 */
async function fileToBase64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  const chunk = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunk) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
  }
  return btoa(binary);
}

interface Refusal {
  error?: string;
  origin?: string;
  hint?: string;
  /** What an attachment refusal says, in the backend's own words — shown to the person as-is. */
  detail?: string;
}

async function readJson(response: Response): Promise<Refusal | null> {
  try {
    return (await response.json()) as Refusal;
  } catch {
    // A body we cannot parse is still a status code we can report.
    return null;
  }
}
