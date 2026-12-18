import { PcmPlayer, type MicCapture, type PlaybackContext } from "./audio";
import {
  Pcm16Framer,
  decodeAudioFrame,
  encodeAudioFrame,
  parseServerMessage,
  type ClientMessage,
  type Proposal,
  type ServerMessage,
  type Work,
} from "./protocol";
import type { RealtimeVoiceSession } from "./api";

export type VoicePhase = "idle" | "connecting" | "live" | "disconnected";
export type VoiceFailure =
  | "microphone"
  | "session"
  | "timeout"
  | "closed"
  | null;

export interface VoiceCaption {
  key: number;
  outputId?: string;
  role: "user" | "assistant";
  text: string;
  interrupted?: boolean;
}

export interface VoiceNotice {
  key: number;
  kind: "notice" | "error";
  text: string;
}

export interface VoiceState {
  phase: VoicePhase;
  failure: VoiceFailure;
  failureDetail?: string;
  muted: boolean;
  userSpeaking: boolean;
  speaking: boolean;
  captions: VoiceCaption[];
  proposal: Proposal | null;
  /** The user answered the proposal; waiting for `proposal.closed`. */
  proposalSubmitted: boolean;
  /** A newer input made the last proposal invalid. */
  proposalExpired: boolean;
  works: Work[];
  notices: VoiceNotice[];
}

export interface VoiceCallDeps {
  chatId: string;
  agentId: string;
  api: {
    createSession(
      chatId: string,
      agentId: string,
    ): Promise<RealtimeVoiceSession>;
    deleteSession(sessionId: string, agentId: string): Promise<unknown>;
    streamUrl(sessionId: string): string;
  };
  openMic(): Promise<MicCapture>;
  createPlayback(): PlaybackContext;
  createSocket(url: string): WebSocket;
  onHistoryChanged(): void;
  readyTimeoutMs?: number;
}

interface Connection {
  ws: WebSocket | null;
  sessionId: string | null;
  mic: MicCapture | null;
  player: PcmPlayer;
  framer: Pcm16Framer | null;
  frameSeq: number;
  outputId: string | null;
  inputSeq: number | null;
  readyTimer: ReturnType<typeof setTimeout> | null;
}

const MAX_CAPTIONS = 8;
const MAX_NOTICES = 3;

export const initialVoiceState: VoiceState = {
  phase: "idle",
  failure: null,
  muted: false,
  userSpeaking: false,
  speaking: false,
  captions: [],
  proposal: null,
  proposalSubmitted: false,
  proposalExpired: false,
  works: [],
  notices: [],
};

/**
 * One voice call bound to one Agent and Chat. Every socket, timer and audio
 * callback carries its connection; events from a replaced connection are
 * ignored. Losing the connection silences playback locally first and never
 * replays a pending confirmation.
 */
export class VoiceCall {
  private state: VoiceState = initialVoiceState;
  private conn: Connection | null = null;
  private listeners = new Set<() => void>();
  private nextKey = 1;

  private readonly deps: VoiceCallDeps;

  constructor(deps: VoiceCallDeps) {
    this.deps = deps;
  }

  getState = (): VoiceState => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Start, or reconnect after a failure. Must run inside a user gesture. */
  async connect(mic?: MicCapture): Promise<void> {
    if (this.state.phase === "connecting" || this.state.phase === "live")
      return;
    const conn: Connection = {
      ws: null,
      sessionId: null,
      mic: null,
      player: null as unknown as PcmPlayer,
      framer: null,
      frameSeq: 0,
      outputId: null,
      inputSeq: null,
      readyTimer: null,
    };
    // Create playback inside the click so the browser allows sound.
    conn.player = new PcmPlayer(this.deps.createPlayback(), (id, status) => {
      if (this.conn !== conn) return;
      this.send(conn, { type: "playback", id, status });
      this.set({
        speaking: conn.player.active,
        ...(status === "interrupted" && {
          captions: this.state.captions.map((caption) =>
            caption.outputId === id
              ? { ...caption, interrupted: true }
              : caption,
          ),
        }),
      });
    });
    this.conn = conn;
    this.set({
      ...initialVoiceState,
      phase: "connecting",
      muted: this.state.muted,
      works: this.state.works,
      captions: this.state.captions,
    });

    try {
      conn.mic = mic ?? (await this.deps.openMic());
    } catch (error) {
      this.fail(conn, "microphone", errorText(error));
      return;
    }
    if (this.conn !== conn) {
      conn.mic.close();
      return;
    }
    conn.framer = new Pcm16Framer(conn.mic.sampleRate);

    let session: RealtimeVoiceSession;
    try {
      session = await this.deps.api.createSession(
        this.deps.chatId,
        this.deps.agentId,
      );
    } catch (error) {
      this.fail(conn, "session", errorText(error));
      return;
    }
    if (this.conn !== conn) {
      void this.deps.api
        .deleteSession(session.session_id, this.deps.agentId)
        .catch(() => undefined);
      return;
    }
    conn.sessionId = session.session_id;

    const ws = this.deps.createSocket(
      this.deps.api.streamUrl(session.session_id),
    );
    ws.binaryType = "arraybuffer";
    conn.ws = ws;
    ws.onopen = () => {
      if (this.conn === conn)
        this.send(conn, { type: "auth", token: session.token });
    };
    ws.onmessage = (event: MessageEvent) => {
      if (this.conn !== conn) return;
      if (typeof event.data === "string") {
        const message = parseServerMessage(event.data);
        if (message) this.handle(conn, message);
      } else if (event.data instanceof ArrayBuffer) {
        this.handleAudio(conn, event.data);
      }
    };
    ws.onclose = () => {
      if (this.conn === conn) this.fail(conn, "closed");
    };
    conn.readyTimer = setTimeout(() => {
      if (this.conn === conn && this.state.phase === "connecting")
        this.fail(conn, "timeout");
    }, this.deps.readyTimeoutMs ?? 15000);
  }

  /** Hang up: stop sound and microphone now, then release the session. */
  hangup(): void {
    const conn = this.conn;
    if (!conn) {
      this.set({ ...initialVoiceState });
      return;
    }
    this.conn = null;
    conn.player
      .interrupt()
      .forEach((id) =>
        this.send(conn, { type: "playback", id, status: "interrupted" }),
      );
    conn.player.close();
    const rest = conn.framer?.flush();
    if (rest && this.state.phase === "live" && !this.state.muted)
      this.sendAudio(conn, rest);
    this.send(conn, { type: "stop" });
    this.release(conn);
    this.set({ ...initialVoiceState });
  }

  /** Stop the assistant's voice locally and ask the host to stop it too. */
  interrupt(): void {
    const conn = this.conn;
    if (!conn || this.state.phase !== "live") return;
    conn.player.interrupt();
    this.send(conn, { type: "interrupt" });
    this.set({ speaking: false });
  }

  toggleMute(): void {
    const conn = this.conn;
    if (!conn || this.state.phase !== "live") return;
    conn.framer?.reset();
    const muted = !this.state.muted;
    this.set({ muted, userSpeaking: false });
    if (muted) this.send(conn, { type: "input.discard" });
  }

  confirm(): void {
    this.answer("confirm");
  }

  dismiss(): void {
    this.answer("dismiss");
  }

  /** Ask the host to propose cancelling one work; it still needs confirming. */
  requestCancel(target: number): void {
    const conn = this.conn;
    if (conn && this.state.phase === "live")
      this.send(conn, { type: "cancel_work", target });
  }

  dismissNotice(key: number): void {
    this.set({ notices: this.state.notices.filter((n) => n.key !== key) });
  }

  private answer(type: "confirm" | "dismiss"): void {
    const conn = this.conn;
    const { proposal, proposalSubmitted, userSpeaking, phase } = this.state;
    if (!conn || phase !== "live" || !proposal || proposalSubmitted) return;
    // A confirmation is frozen while the user is speaking.
    if (type === "confirm" && userSpeaking) return;
    if (conn.inputSeq !== null && proposal.input_seq !== conn.inputSeq) return;
    this.send(conn, {
      type,
      command_id: proposal.command_id,
      input_seq: proposal.input_seq,
    });
    if (type === "dismiss")
      this.set({ proposal: null, proposalSubmitted: false });
    else this.set({ proposalSubmitted: true });
  }

  private handle(conn: Connection, message: ServerMessage): void {
    switch (message.type) {
      case "ready":
        if (conn.readyTimer) clearTimeout(conn.readyTimer);
        conn.readyTimer = null;
        this.set({ phase: "live", works: message.works });
        if (conn.mic) conn.mic.onChunk = (chunk) => this.handleMic(conn, chunk);
        return;
      case "input.start": {
        conn.inputSeq = message.input_seq;
        // The user is talking over the assistant: silence it here first.
        conn.player.interrupt();
        const expired = Boolean(this.state.proposal);
        this.set({
          userSpeaking: !this.state.muted,
          speaking: false,
          proposal: null,
          proposalSubmitted: false,
          proposalExpired: expired || this.state.proposalExpired,
        });
        return;
      }
      case "input.end":
        this.set({ userSpeaking: false });
        return;
      case "input.final":
        if (message.text.trim())
          this.addCaption({ role: "user", text: message.text });
        return;
      case "output.start":
        conn.outputId = message.id;
        conn.player.begin(message.id);
        this.set({ speaking: conn.player.active });
        return;
      case "output.end":
        if (conn.outputId === message.id) conn.outputId = null;
        conn.player.end(message.id);
        if (message.text.trim())
          this.addCaption({
            role: "assistant",
            outputId: message.id,
            text: message.text,
            interrupted: message.interrupted,
          });
        this.set({ speaking: conn.player.active });
        return;
      case "proposal": {
        const proposal: Proposal = {
          command_id: message.command_id,
          input_seq: message.input_seq,
          transcript: message.transcript,
          actions: message.actions,
        };
        if (
          this.state.userSpeaking ||
          (conn.inputSeq !== null && proposal.input_seq !== conn.inputSeq)
        )
          return;
        this.set({
          proposal,
          proposalSubmitted: false,
          proposalExpired: false,
        });
        return;
      }
      case "proposal.closed":
        this.set({
          proposal: null,
          proposalSubmitted: false,
          proposalExpired: false,
        });
        return;
      case "works":
        this.set({ works: message.works });
        return;
      case "history.changed":
        this.deps.onHistoryChanged();
        return;
      case "notice":
      case "error":
        this.set({
          notices: [
            ...this.state.notices,
            { key: this.nextKey++, kind: message.type, text: message.message },
          ].slice(-MAX_NOTICES),
        });
        return;
    }
  }

  private handleAudio(conn: Connection, data: ArrayBuffer): void {
    const id = conn.outputId;
    if (!id) return;
    const frame = decodeAudioFrame(data);
    if (frame) conn.player.push(id, frame.seq, frame.samples);
    else conn.player.fail(id);
  }

  private handleMic(conn: Connection, chunk: Float32Array): void {
    if (this.conn !== conn || this.state.muted || !conn.framer) return;
    for (const frame of conn.framer.push(chunk)) this.sendAudio(conn, frame);
  }

  private sendAudio(conn: Connection, samples: Int16Array): void {
    const ws = conn.ws;
    if (ws?.readyState !== WebSocket.OPEN) return;
    // Drop the connection before a gap or stale audio can become a command.
    if (ws.bufferedAmount > 32000) {
      this.fail(conn, "closed");
      return;
    }
    ws.send(encodeAudioFrame(conn.frameSeq++, samples));
  }

  private send(conn: Connection, message: ClientMessage): void {
    const ws = conn.ws;
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
  }

  /** Lose the connection: silence locally, keep works, never replay. */
  private fail(conn: Connection, failure: VoiceFailure, detail?: string): void {
    if (this.conn !== conn) return;
    this.conn = null;
    conn.player.close();
    this.release(conn);
    this.set({
      phase: "disconnected",
      failure,
      failureDetail: detail,
      userSpeaking: false,
      speaking: false,
      proposal: null,
      proposalSubmitted: false,
      proposalExpired: false,
    });
  }

  private release(conn: Connection): void {
    if (conn.readyTimer) clearTimeout(conn.readyTimer);
    conn.readyTimer = null;
    conn.mic?.close();
    const ws = conn.ws;
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.onerror = null;
      if (
        ws.readyState === WebSocket.CONNECTING ||
        ws.readyState === WebSocket.OPEN
      )
        ws.close(1000);
    }
    if (conn.sessionId)
      void this.deps.api
        .deleteSession(conn.sessionId, this.deps.agentId)
        .catch(() => undefined);
  }

  private addCaption(caption: Omit<VoiceCaption, "key">): void {
    this.set({
      captions: [
        ...this.state.captions,
        { ...caption, key: this.nextKey++ },
      ].slice(-MAX_CAPTIONS),
    });
  }

  private set(patch: Partial<VoiceState>): void {
    this.state = { ...this.state, ...patch };
    this.listeners.forEach((listener) => listener());
  }
}

function errorText(error: unknown): string | undefined {
  return error instanceof Error ? error.message : undefined;
}
