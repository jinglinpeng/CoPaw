import { describe, expect, it } from "vitest";
import {
  INPUT_FRAME_SAMPLES,
  Pcm16Framer,
  decodeAudioFrame,
  encodeAudioFrame,
  parseServerMessage,
} from "./protocol";

describe("realtime voice audio frames", () => {
  it("encodes a big-endian frame number and little-endian PCM16", () => {
    const buffer = encodeAudioFrame(258, Int16Array.from([1, -2]));
    expect([...new Uint8Array(buffer)]).toEqual([0, 0, 1, 2, 1, 0, 0xfe, 0xff]);
  });

  it("decodes downstream frames and rejects malformed lengths", () => {
    const frame = decodeAudioFrame(
      encodeAudioFrame(7, Int16Array.from([16384, -32768])),
    );
    expect(frame?.seq).toBe(7);
    expect([...frame!.samples]).toEqual([0.5, -1]);
    expect(decodeAudioFrame(new ArrayBuffer(3))).toBeNull();
    expect(decodeAudioFrame(new ArrayBuffer(7))).toBeNull();
  });

  it("resamples 48 kHz input into 20 ms 16 kHz frames and flushes a short tail", () => {
    const framer = new Pcm16Framer(48000);
    const frames: Int16Array[] = [];
    // 50 ms of audio in uneven chunks.
    const total = 2400;
    let sent = 0;
    for (const size of [128, 1000, 7, 1265]) {
      frames.push(...framer.push(new Float32Array(size).fill(0.25)));
      sent += size;
    }
    expect(sent).toBe(total);
    expect(frames).toHaveLength(2);
    frames.forEach((f) => expect(f).toHaveLength(INPUT_FRAME_SAMPLES));
    expect(frames[0][0]).toBe(Math.round(0.25 * 32767));
    const tail = framer.flush();
    expect(tail!.length).toBeGreaterThan(150);
    expect(tail!.length).toBeLessThan(INPUT_FRAME_SAMPLES);
    expect(framer.flush()).toBeNull();
  });

  it("passes 16 kHz input through without changing the sample count", () => {
    const framer = new Pcm16Framer(16000);
    const frames = framer.push(new Float32Array(INPUT_FRAME_SAMPLES + 1));
    expect(frames).toHaveLength(1);
    expect(framer.flush()).toBeNull();
  });
});

describe("parseServerMessage", () => {
  it("accepts every documented message", () => {
    const works = [{ id: 1, title: "A", status: "running", result: "r" }];
    const cases: unknown[] = [
      { type: "ready", works },
      { type: "input.start", input_seq: 0 },
      { type: "input.end" },
      { type: "input.final", text: "hi" },
      { type: "output.start", id: "o1" },
      { type: "output.end", id: "o1", text: "ok", interrupted: false },
      {
        type: "proposal",
        command_id: "c1",
        input_seq: 2,
        transcript: "cancel B",
        actions: [
          { op: "cancel", target: 2 },
          { op: "start", text: "D" },
        ],
      },
      { type: "proposal.closed" },
      { type: "works", works },
      { type: "history.changed" },
      { type: "notice", message: "n" },
      { type: "error", message: "e" },
    ];
    for (const message of cases) {
      expect(parseServerMessage(JSON.stringify(message))).toEqual(message);
    }
  });

  it("rejects malformed frames and maps unknown work states to unknown", () => {
    expect(parseServerMessage("not json")).toBeNull();
    expect(
      parseServerMessage('{"type":"input.start","input_seq":-1}'),
    ).toBeNull();
    expect(
      parseServerMessage(
        '{"type":"proposal","command_id":"c","input_seq":0,"transcript":"x","actions":[{"op":"delete"}]}',
      ),
    ).toBeNull();
    expect(
      parseServerMessage(
        '{"type":"proposal","command_id":"c","input_seq":0,"transcript":"x","actions":[]}',
      ),
    ).toBeNull();
    expect(parseServerMessage('{"type":"output.end","id":"o"}')).toBeNull();
    expect(parseServerMessage('{"type":"mystery"}')).toBeNull();
    expect(
      parseServerMessage(
        '{"type":"works","works":[{"id":1,"title":"A","status":"paused"}]}',
      ),
    ).toEqual({
      type: "works",
      works: [{ id: 1, title: "A", status: "unknown" }],
    });
  });
});
