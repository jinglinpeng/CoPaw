/**
 * Wire format shared with the host's realtime voice stream.
 *
 * Binary frames in both directions: 4-byte big-endian uint32 frame number
 * followed by little-endian PCM16 mono samples. Upstream is 16 kHz in 20 ms
 * frames numbered from 0 per connection; downstream is 24 kHz numbered from
 * 0 per output.
 */

export const INPUT_SAMPLE_RATE = 16000;
export const OUTPUT_SAMPLE_RATE = 24000;
export const INPUT_FRAME_SAMPLES = INPUT_SAMPLE_RATE / 50; // 20 ms

export const WORK_STATUSES = [
  "accepted",
  "running",
  "waiting",
  "completed",
  "failed",
  "cancel_requested",
  "cancelled",
  "unknown",
] as const;
export type WorkStatus = (typeof WORK_STATUSES)[number];
const TERMINAL: ReadonlySet<string> = new Set([
  "completed",
  "failed",
  "cancelled",
  "unknown",
]);

export interface Work {
  id: number;
  title: string;
  status: WorkStatus;
  result?: string;
}

export function isWorkActive(work: Work): boolean {
  return !TERMINAL.has(work.status) && work.status !== "cancel_requested";
}

export interface ProposalAction {
  op: "start" | "amend" | "cancel";
  target?: number;
  text?: string;
}

export interface Proposal {
  command_id: string;
  input_seq: number;
  transcript: string;
  actions: ProposalAction[];
}

export type ServerMessage =
  | { type: "ready"; works: Work[] }
  | { type: "input.start"; input_seq: number }
  | { type: "input.end" }
  | { type: "input.final"; text: string }
  | { type: "output.start"; id: string }
  | { type: "output.end"; id: string; text: string; interrupted: boolean }
  | ({ type: "proposal" } & Proposal)
  | { type: "proposal.closed" }
  | { type: "works"; works: Work[] }
  | { type: "history.changed" }
  | { type: "notice" | "error"; message: string };

export type PlaybackStatus = "started" | "drained" | "interrupted" | "failed";

export type ClientMessage =
  | { type: "auth"; token: string }
  | { type: "interrupt" }
  | { type: "input.discard" }
  | { type: "confirm" | "dismiss"; command_id: string; input_seq: number }
  | { type: "playback"; id: string; status: PlaybackStatus }
  | { type: "stop" }
  | { type: "cancel_work"; target: number };

const isObj = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isSeq = (v: unknown): v is number =>
  typeof v === "number" && Number.isInteger(v) && v >= 0;

function parseWork(v: unknown): Work | null {
  if (!isObj(v) || !isSeq(v.id) || !isStr(v.title) || !isStr(v.status))
    return null;
  const status = (WORK_STATUSES as readonly string[]).includes(v.status)
    ? (v.status as WorkStatus)
    : "unknown";
  return {
    id: v.id,
    title: v.title,
    status,
    ...(isStr(v.result) ? { result: v.result } : {}),
  };
}

function parseWorks(v: unknown): Work[] | null {
  if (!Array.isArray(v)) return null;
  const works = v.map(parseWork);
  return works.every((w): w is Work => w !== null) ? works : null;
}

function parseAction(v: unknown): ProposalAction | null {
  if (!isObj(v) || !["start", "amend", "cancel"].includes(v.op as string))
    return null;
  if (v.target !== undefined && !isSeq(v.target)) return null;
  if (v.text !== undefined && !isStr(v.text)) return null;
  return {
    op: v.op as ProposalAction["op"],
    ...(v.target !== undefined ? { target: v.target as number } : {}),
    ...(v.text !== undefined ? { text: v.text as string } : {}),
  };
}

/** Validate one downstream JSON frame; malformed frames return null. */
export function parseServerMessage(raw: string): ServerMessage | null {
  let v: unknown;
  try {
    v = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isObj(v) || !isStr(v.type)) return null;
  switch (v.type) {
    case "ready":
    case "works": {
      const works = parseWorks(v.works);
      return works ? { type: v.type, works } : null;
    }
    case "input.start":
      return isSeq(v.input_seq)
        ? { type: "input.start", input_seq: v.input_seq }
        : null;
    case "input.end":
    case "proposal.closed":
    case "history.changed":
      return { type: v.type };
    case "input.final":
      return isStr(v.text) ? { type: "input.final", text: v.text } : null;
    case "output.start":
      return isStr(v.id) ? { type: "output.start", id: v.id } : null;
    case "output.end":
      return isStr(v.id) && isStr(v.text) && typeof v.interrupted === "boolean"
        ? {
            type: "output.end",
            id: v.id,
            text: v.text,
            interrupted: v.interrupted,
          }
        : null;
    case "proposal": {
      if (
        !isStr(v.command_id) ||
        !isSeq(v.input_seq) ||
        !isStr(v.transcript) ||
        !Array.isArray(v.actions) ||
        v.actions.length === 0
      )
        return null;
      const actions = v.actions.map(parseAction);
      if (!actions.every((a): a is ProposalAction => a !== null)) return null;
      return {
        type: "proposal",
        command_id: v.command_id,
        input_seq: v.input_seq,
        transcript: v.transcript,
        actions,
      };
    }
    case "notice":
    case "error":
      return isStr(v.message) ? { type: v.type, message: v.message } : null;
    default:
      return null;
  }
}

/** Build one upstream binary frame. */
export function encodeAudioFrame(
  seq: number,
  samples: Int16Array,
): ArrayBuffer {
  const buffer = new ArrayBuffer(4 + samples.length * 2);
  const view = new DataView(buffer);
  view.setUint32(0, seq >>> 0, false);
  for (let i = 0; i < samples.length; i++) {
    view.setInt16(4 + i * 2, samples[i], true);
  }
  return buffer;
}

/** Split one downstream binary frame; malformed frames return null. */
export function decodeAudioFrame(
  buffer: ArrayBuffer,
): { seq: number; samples: Float32Array } | null {
  if (buffer.byteLength < 4 || (buffer.byteLength - 4) % 2 !== 0) return null;
  const view = new DataView(buffer);
  const seq = view.getUint32(0, false);
  const count = (buffer.byteLength - 4) / 2;
  const samples = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    samples[i] = view.getInt16(4 + i * 2, true) / 32768;
  }
  return { seq, samples };
}

/**
 * Resample float microphone audio to 16 kHz PCM16 and cut 20 ms frames.
 * Linear interpolation keeps the fractional read position across chunks.
 */
export class Pcm16Framer {
  private readonly step: number;
  private pos = 0; // read position relative to `prev` sample
  private prev = 0;
  private hasPrev = false;
  private pending: number[] = [];

  constructor(inputRate: number) {
    this.step = inputRate / INPUT_SAMPLE_RATE;
  }

  push(chunk: Float32Array): Int16Array[] {
    // Virtual input: [prev, ...chunk]; index 0 is prev.
    const at = (i: number) =>
      this.hasPrev ? (i === 0 ? this.prev : chunk[i - 1]) : chunk[i];
    const length = chunk.length + (this.hasPrev ? 1 : 0);
    let pos = this.pos;
    while (Math.floor(pos) + 1 < length) {
      const i = Math.floor(pos);
      const frac = pos - i;
      const sample = at(i) + (at(i + 1) - at(i)) * frac;
      this.pending.push(toPcm16(sample));
      pos += this.step;
    }
    if (length > 0) {
      this.prev = at(length - 1);
      this.hasPrev = true;
      this.pos = pos - (length - 1);
    }
    const frames: Int16Array[] = [];
    while (this.pending.length >= INPUT_FRAME_SAMPLES) {
      frames.push(Int16Array.from(this.pending.splice(0, INPUT_FRAME_SAMPLES)));
    }
    return frames;
  }

  /** Return the remaining short frame, if any, and clear buffered audio. */
  flush(): Int16Array | null {
    const rest = this.pending.length ? Int16Array.from(this.pending) : null;
    this.reset();
    return rest;
  }

  reset(): void {
    this.pending = [];
    this.pos = 0;
    this.hasPrev = false;
    this.prev = 0;
  }
}

function toPcm16(sample: number): number {
  const clamped = Math.max(-1, Math.min(1, sample));
  return clamped < 0
    ? Math.round(clamped * 32768)
    : Math.round(clamped * 32767);
}
