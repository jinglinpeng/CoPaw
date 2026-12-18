import { vi } from "vitest";
import type { MicCapture, PlaybackContext } from "./audio";
import { encodeAudioFrame } from "./protocol";

/** Minimal WebSocket stand-in driven by the test. */
export class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  readyState = 0;
  binaryType = "blob";
  sent: Array<string | ArrayBuffer> = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  readonly url: string;

  constructor(url: string) {
    this.url = url;
  }

  send(data: string | ArrayBuffer) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.();
  }
  receive(message: object) {
    this.onmessage?.({ data: JSON.stringify(message) });
  }
  receiveAudio(seq: number, samples: number[]) {
    this.onmessage?.({ data: encodeAudioFrame(seq, Int16Array.from(samples)) });
  }
  drop() {
    this.readyState = 3;
    this.onclose?.();
  }
  json() {
    return this.sent
      .filter((d): d is string => typeof d === "string")
      .map((d) => JSON.parse(d));
  }
  binary() {
    return this.sent.filter((d): d is ArrayBuffer => d instanceof ArrayBuffer);
  }
}

export function fakeMic(sampleRate = 16000) {
  const mic: MicCapture & { closed: boolean } = {
    sampleRate,
    onChunk: null,
    closed: false,
    close() {
      mic.closed = true;
      mic.onChunk = null;
    },
  };
  return mic;
}

export interface FakeSource {
  start: ReturnType<typeof vi.fn>;
  stop: ReturnType<typeof vi.fn>;
  onended: (() => void) | null;
  startedAt?: number;
}

export function fakePlayback() {
  const sources: FakeSource[] = [];
  const ctx = {
    currentTime: 0,
    destination: {} as AudioNode,
    closed: false,
    sources,
    createBuffer: (_c: number, length: number, rate: number) =>
      ({
        duration: length / rate,
        getChannelData: () => new Float32Array(length),
      }) as unknown as AudioBuffer,
    createBufferSource: () => {
      const source: FakeSource & Record<string, unknown> = {
        buffer: null,
        onended: null,
        connect: vi.fn(),
        disconnect: vi.fn(),
        start: vi.fn((at: number) => {
          source.startedAt = at;
        }),
        stop: vi.fn(),
      };
      sources.push(source);
      return source as unknown as AudioBufferSourceNode;
    },
    resume: () => Promise.resolve(),
    close: () => {
      ctx.closed = true;
      return Promise.resolve();
    },
  };
  return ctx as PlaybackContext & typeof ctx;
}
