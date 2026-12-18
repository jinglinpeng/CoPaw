import { OUTPUT_SAMPLE_RATE, type PlaybackStatus } from "./protocol";

/** Microphone audio as float chunks at the capture context's rate. */
export interface MicCapture {
  readonly sampleRate: number;
  onChunk: ((chunk: Float32Array) => void) | null;
  close(): void;
}

// Batches ~20 ms of the first input channel per message to the main thread.
const WORKLET_SOURCE = `
class QwenPawMicTap extends AudioWorkletProcessor {
  constructor() {
    super();
    this.size = Math.max(128, Math.round(sampleRate / 50));
    this.buf = new Float32Array(this.size);
    this.fill = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) {
      for (let i = 0; i < ch.length; i++) {
        this.buf[this.fill++] = ch[i];
        if (this.fill === this.size) {
          this.port.postMessage(this.buf.slice(0));
          this.fill = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor("qwenpaw-mic-tap", QwenPawMicTap);
`;

/** Open the microphone with echo cancellation and tap it with AudioWorklet. */
export async function openMicCapture(): Promise<MicCapture> {
  if (
    !navigator.mediaDevices?.getUserMedia ||
    typeof AudioWorkletNode === "undefined"
  ) {
    throw new Error("unsupported");
  }
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      channelCount: 1,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });
  const stopTracks = () => stream.getTracks().forEach((t) => t.stop());
  let ctx: AudioContext | null = null;
  try {
    ctx = new AudioContext();
    const url = URL.createObjectURL(
      new Blob([WORKLET_SOURCE], { type: "text/javascript" }),
    );
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }
    const source = ctx.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(ctx, "qwenpaw-mic-tap", {
      numberOfInputs: 1,
      numberOfOutputs: 0,
      channelCount: 1,
      channelCountMode: "explicit",
    });
    source.connect(node);
    const audioCtx = ctx;
    const capture: MicCapture = {
      sampleRate: audioCtx.sampleRate,
      onChunk: null,
      close() {
        capture.onChunk = null;
        node.port.onmessage = null;
        try {
          source.disconnect();
          node.disconnect();
        } catch {
          // already disconnected
        }
        stopTracks();
        void audioCtx.close().catch(() => undefined);
      },
    };
    node.port.onmessage = (event: MessageEvent<Float32Array>) => {
      capture.onChunk?.(event.data);
    };
    if (audioCtx.state === "suspended") await audioCtx.resume();
    return capture;
  } catch (error) {
    stopTracks();
    void ctx?.close().catch(() => undefined);
    throw error;
  }
}

/** The subset of AudioContext the player needs; tests pass a fake. */
export interface PlaybackContext {
  readonly currentTime: number;
  createBuffer(channels: number, length: number, rate: number): AudioBuffer;
  createBufferSource(): AudioBufferSourceNode;
  readonly destination: AudioNode;
  resume(): Promise<void>;
  close(): Promise<void>;
}

interface OutputState {
  id: string;
  nextSeq: number;
  sources: Set<AudioBufferSourceNode>;
  startTimer: ReturnType<typeof setTimeout> | null;
  started: boolean;
  ended: boolean;
}

/**
 * Plays 24 kHz PCM outputs in arrival order. The output being received is
 * `receiving`; earlier ones may still be draining. An output that is
 * interrupted, fails or belongs to a closed player is dead for good: its late
 * frames are dropped and it is never played again.
 */
export class PcmPlayer {
  private receiving: OutputState | null = null;
  private readonly live = new Set<OutputState>();
  private readonly dead = new Set<string>();
  private nextTime = 0;
  private closed = false;

  private readonly ctx: PlaybackContext;
  private readonly report: (id: string, status: PlaybackStatus) => void;

  constructor(
    ctx: PlaybackContext,
    report: (id: string, status: PlaybackStatus) => void,
  ) {
    this.ctx = ctx;
    this.report = report;
  }

  /** True while any output is queued or audible. */
  get active(): boolean {
    return this.live.size > 0;
  }

  begin(id: string): void {
    if (this.closed || this.dead.has(id)) return;
    if (this.receiving) this.end(this.receiving.id);
    const out: OutputState = {
      id,
      nextSeq: 0,
      sources: new Set(),
      startTimer: null,
      started: false,
      ended: false,
    };
    this.receiving = out;
    this.live.add(out);
  }

  /** Queue one downstream frame for the output being received. */
  push(id: string, seq: number, samples: Float32Array): void {
    const out = this.receiving;
    if (this.closed || !out || out.id !== id) return;
    if (seq !== out.nextSeq) {
      this.stop(out, "failed");
      return;
    }
    out.nextSeq += 1;
    if (!samples.length) return;
    const buffer = this.ctx.createBuffer(1, samples.length, OUTPUT_SAMPLE_RATE);
    buffer.getChannelData(0).set(samples);
    const source = this.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.ctx.destination);
    const now = this.ctx.currentTime;
    const at = Math.max(now + 0.03, this.nextTime);
    this.nextTime = at + buffer.duration;
    out.sources.add(source);
    source.onended = () => {
      out.sources.delete(source);
      this.maybeDrained(out);
    };
    source.start(at);
    if (!out.started && !out.startTimer) {
      out.startTimer = setTimeout(
        () => {
          out.startTimer = null;
          if (!this.live.has(out)) return;
          out.started = true;
          this.report(out.id, "started");
          this.maybeDrained(out);
        },
        Math.max(0, (at - now) * 1000),
      );
    }
  }

  /** A malformed frame arrived for this output: drop the rest of it. */
  fail(id: string): void {
    const out = this.receiving;
    if (out && out.id === id) this.stop(out, "failed");
  }

  /** The server finished sending this output. */
  end(id: string): void {
    const out = this.receiving;
    if (!out || out.id !== id) return;
    this.receiving = null;
    out.ended = true;
    // Text-only output: nothing was played and nothing is reported.
    if (!out.sources.size && !out.started && !out.startTimer) {
      this.live.delete(out);
      return;
    }
    this.maybeDrained(out);
  }

  /** Stop sound now and invalidate every queued output. Returns their ids. */
  interrupt(): string[] {
    const ids: string[] = [];
    for (const out of [...this.live]) {
      ids.push(out.id);
      this.stop(out, "interrupted");
    }
    return ids;
  }

  /** Silence immediately without reporting (the connection is gone). */
  close(): void {
    if (this.closed) return;
    this.closed = true;
    for (const out of this.live) this.silence(out);
    this.live.clear();
    this.receiving = null;
    void this.ctx.close().catch(() => undefined);
  }

  private maybeDrained(out: OutputState): void {
    if (!this.live.has(out) || !out.ended || out.sources.size) return;
    if (!out.started) return; // wait for the start timer
    this.live.delete(out);
    this.report(out.id, "drained");
  }

  private silence(out: OutputState): void {
    this.dead.add(out.id);
    if (out.startTimer) clearTimeout(out.startTimer);
    out.startTimer = null;
    for (const source of out.sources) {
      source.onended = null;
      try {
        source.stop();
        source.disconnect();
      } catch {
        // not started or already stopped
      }
    }
    out.sources.clear();
  }

  private stop(out: OutputState, status: "interrupted" | "failed"): void {
    this.silence(out);
    this.live.delete(out);
    if (this.receiving === out) this.receiving = null;
    if (!this.live.size) this.nextTime = 0;
    this.report(out.id, status);
  }
}
