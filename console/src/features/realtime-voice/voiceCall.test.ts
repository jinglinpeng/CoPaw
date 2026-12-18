import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PcmPlayer } from "./audio";
import { INPUT_FRAME_SAMPLES } from "./protocol";
import { FakeSocket, fakeMic, fakePlayback } from "./testFakes";
import { VoiceCall } from "./voiceCall";

const proposal = {
  type: "proposal",
  command_id: "cmd-1",
  input_seq: 3,
  transcript: "取消第二项，再做 D",
  actions: [
    { op: "cancel", target: 2 },
    { op: "start", text: "D" },
  ],
};

function setup() {
  const sockets: FakeSocket[] = [];
  const mics: ReturnType<typeof fakeMic>[] = [];
  const playbacks: ReturnType<typeof fakePlayback>[] = [];
  let sessions = 0;
  const api = {
    createSession: vi.fn(async () => ({
      session_id: `s${++sessions}`,
      token: `t${sessions}`,
    })),
    deleteSession: vi.fn(async () => undefined),
    streamUrl: (id: string) =>
      `ws://host/api/realtime-voice/sessions/${id}/stream`,
  };
  const onHistoryChanged = vi.fn();
  const call = new VoiceCall({
    chatId: "chat-1",
    agentId: "agent-a",
    api,
    openMic: async () => {
      const mic = fakeMic();
      mics.push(mic);
      return mic;
    },
    createPlayback: () => {
      const ctx = fakePlayback();
      playbacks.push(ctx);
      return ctx;
    },
    createSocket: (url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket as unknown as WebSocket;
    },
    onHistoryChanged,
    readyTimeoutMs: 1000,
  });
  const live = async () => {
    await call.connect();
    const socket = sockets[sockets.length - 1];
    socket.open();
    socket.receive({ type: "ready", works: [] });
    return socket;
  };
  return { call, api, sockets, mics, playbacks, onHistoryChanged, live };
}

describe("VoiceCall", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("authenticates with the first frame and keeps credentials out of the URL", async () => {
    const { call, api, sockets } = setup();
    await call.connect();
    expect(api.createSession).toHaveBeenCalledWith("chat-1", "agent-a");
    const socket = sockets[0];
    expect(socket.url).toBe("ws://host/api/realtime-voice/sessions/s1/stream");
    expect(socket.url).not.toContain("t1");
    expect(call.getState().phase).toBe("connecting");
    socket.open();
    expect(socket.json()).toEqual([{ type: "auth", token: "t1" }]);
    socket.receive({
      type: "ready",
      works: [{ id: 1, title: "A", status: "running" }],
    });
    expect(call.getState().phase).toBe("live");
    expect(call.getState().works).toHaveLength(1);
  });

  it("streams numbered 20 ms frames only after ready and while unmuted", async () => {
    const { call, sockets, mics } = setup();
    await call.connect();
    const socket = sockets[0];
    socket.open();
    mics[0].onChunk?.(new Float32Array(1000));
    expect(socket.binary()).toHaveLength(0);
    socket.receive({ type: "ready", works: [] });
    mics[0].onChunk!(new Float32Array(INPUT_FRAME_SAMPLES * 2 + 1));
    const frames = socket.binary();
    expect(frames).toHaveLength(2);
    expect(frames.map((f) => new DataView(f).getUint32(0, false))).toEqual([
      0, 1,
    ]);
    expect(frames[0].byteLength).toBe(4 + INPUT_FRAME_SAMPLES * 2);
    socket.receive({ type: "input.start", input_seq: 1 });
    call.toggleMute();
    expect(call.getState().userSpeaking).toBe(false);
    expect(socket.json().slice(-1)[0]).toEqual({ type: "input.discard" });
    mics[0].onChunk!(new Float32Array(INPUT_FRAME_SAMPLES * 3));
    expect(socket.binary()).toHaveLength(2);
    call.toggleMute();
    expect(
      socket.json().filter((m) => m.type === "input.discard"),
    ).toHaveLength(1);
    mics[0].onChunk!(new Float32Array(INPUT_FRAME_SAMPLES + 1));
    expect(new DataView(socket.binary()[2]).getUint32(0, false)).toBe(2);
  });

  it("confirms the whole proposal with its command and input numbers", async () => {
    const { call, live } = setup();
    const socket = await live();
    socket.receive({ type: "input.start", input_seq: 3 });
    socket.receive({ type: "input.end" });
    socket.receive({ type: "input.final", text: proposal.transcript });
    socket.receive(proposal);
    expect(call.getState().proposal?.actions).toHaveLength(2);
    call.confirm();
    call.confirm();
    expect(socket.json().filter((m) => m.type === "confirm")).toEqual([
      { type: "confirm", command_id: "cmd-1", input_seq: 3 },
    ]);
    expect(call.getState().proposalSubmitted).toBe(true);
    socket.receive({ type: "proposal.closed" });
    expect(call.getState().proposal).toBeNull();
  });

  it("invalidates a proposal as soon as a new input starts", async () => {
    const { call, live } = setup();
    const socket = await live();
    socket.receive({ type: "input.start", input_seq: 3 });
    socket.receive({ type: "input.end" });
    socket.receive(proposal);
    socket.receive({ type: "input.start", input_seq: 4 });
    expect(call.getState().proposal).toBeNull();
    expect(call.getState().proposalExpired).toBe(true);
    call.confirm();
    // A late proposal for the old input is ignored.
    socket.receive({ type: "input.end" });
    socket.receive(proposal);
    expect(call.getState().proposal).toBeNull();
    expect(socket.json().some((m) => m.type === "confirm")).toBe(false);
  });

  it("dismisses and requests cancellation through a proposal", async () => {
    const { call, live } = setup();
    const socket = await live();
    socket.receive({ ...proposal, input_seq: 0 });
    call.dismiss();
    call.requestCancel(2);
    expect(socket.json().slice(1)).toEqual([
      { type: "dismiss", command_id: "cmd-1", input_seq: 0 },
      { type: "cancel_work", target: 2 },
    ]);
    expect(call.getState().proposal).toBeNull();
  });

  it("plays output, reports playback and stops locally on interrupt", async () => {
    const { call, live, playbacks } = setup();
    const socket = await live();
    socket.receive({ type: "output.start", id: "o1" });
    socket.receiveAudio(0, [1, 2, 3]);
    socket.receiveAudio(1, [4]);
    expect(playbacks[0].sources).toHaveLength(2);
    expect(call.getState().speaking).toBe(true);
    vi.runAllTimers();
    expect(socket.json()).toContainEqual({
      type: "playback",
      id: "o1",
      status: "started",
    });
    call.interrupt();
    expect(
      playbacks[0].sources.every((s) => s.stop.mock.calls.length === 1),
    ).toBe(true);
    const sent = socket.json();
    expect(sent).toContainEqual({
      type: "playback",
      id: "o1",
      status: "interrupted",
    });
    expect(sent[sent.length - 1]).toEqual({ type: "interrupt" });
    // Late frames of the interrupted output are never played.
    socket.receiveAudio(2, [5]);
    expect(playbacks[0].sources).toHaveLength(2);
    socket.receive({
      type: "output.end",
      id: "o1",
      text: "好的",
      interrupted: true,
    });
    expect(call.getState().captions).toEqual([
      {
        key: expect.any(Number),
        outputId: "o1",
        role: "assistant",
        text: "好的",
        interrupted: true,
      },
    ]);
  });

  it("stops playback when the user starts talking", async () => {
    const { live, playbacks } = setup();
    const socket = await live();
    socket.receive({ type: "output.start", id: "o1" });
    socket.receiveAudio(0, [1]);
    socket.receive({ type: "input.start", input_seq: 0 });
    expect(playbacks[0].sources[0].stop).toHaveBeenCalled();
    expect(socket.json()).toContainEqual({
      type: "playback",
      id: "o1",
      status: "interrupted",
    });
  });

  it("marks a caption interrupted even when generation ended before playback", async () => {
    const { call, live } = setup();
    const socket = await live();
    socket.receive({ type: "output.start", id: "done" });
    socket.receiveAudio(0, [1, 2, 3]);
    socket.receive({
      type: "output.end",
      id: "done",
      text: "hello",
      interrupted: false,
    });
    socket.receive({ type: "input.start", input_seq: 1 });
    expect(call.getState().captions[0].interrupted).toBe(true);
  });

  it("silences locally and drops pending confirmations when the connection closes", async () => {
    const { call, api, live, playbacks, mics } = setup();
    const socket = await live();
    socket.receive({ ...proposal, input_seq: 0 });
    socket.receive({ type: "output.start", id: "o1" });
    socket.receiveAudio(0, [1]);
    socket.drop();
    const state = call.getState();
    expect(state.phase).toBe("disconnected");
    expect(state.failure).toBe("closed");
    expect(state.proposal).toBeNull();
    expect(playbacks[0].closed).toBe(true);
    expect(playbacks[0].sources[0].stop).toHaveBeenCalled();
    expect(mics[0].closed).toBe(true);
    expect(api.deleteSession).toHaveBeenCalledWith("s1", "agent-a");
  });

  it("reconnects with a new session and ignores the old socket", async () => {
    const { call, sockets, live, onHistoryChanged } = setup();
    const first = await live();
    first.drop();
    const second = await live();
    expect(sockets).toHaveLength(2);
    expect(second.json()[0]).toEqual({ type: "auth", token: "t2" });
    // Nothing is replayed on the new connection.
    expect(second.json()).toHaveLength(1);
    first.receive({ type: "history.changed" });
    first.receive({
      type: "works",
      works: [{ id: 9, title: "x", status: "running" }],
    });
    expect(onHistoryChanged).not.toHaveBeenCalled();
    expect(call.getState().works).toEqual([]);
    second.receive({ type: "history.changed" });
    expect(onHistoryChanged).toHaveBeenCalledOnce();
  });

  it("hangs up: flushes the short last frame, sends stop and releases the session", async () => {
    const { call, api, live, mics } = setup();
    const socket = await live();
    mics[0].onChunk!(new Float32Array(INPUT_FRAME_SAMPLES + 101));
    call.hangup();
    const binary = socket.binary();
    expect(binary).toHaveLength(2);
    expect(binary[1].byteLength).toBe(4 + 100 * 2);
    expect(socket.json().pop()).toEqual({ type: "stop" });
    expect(socket.closed).toBe(true);
    expect(api.deleteSession).toHaveBeenCalledWith("s1", "agent-a");
    expect(call.getState().phase).toBe("idle");
  });

  it("times out when the host never becomes ready", async () => {
    const { call, sockets } = setup();
    await call.connect();
    sockets[0].open();
    vi.advanceTimersByTime(1000);
    expect(call.getState().phase).toBe("disconnected");
    expect(call.getState().failure).toBe("timeout");
  });

  it("releases a session created after the call was hung up", async () => {
    const { call, api, sockets } = setup();
    const pending = call.connect();
    call.hangup();
    await pending;
    expect(sockets).toHaveLength(0);
    // Hung up before the microphone resolved: no session was created.
    expect(api.createSession).not.toHaveBeenCalled();
  });
});

describe("PcmPlayer", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("reports drained after every buffer finishes and fails on a frame gap", () => {
    const ctx = fakePlayback();
    const report = vi.fn();
    const player = new PcmPlayer(ctx, report);
    player.begin("a");
    player.push("a", 0, new Float32Array(240));
    player.push("a", 1, new Float32Array(240));
    expect(ctx.sources[1].startedAt).toBeCloseTo(
      ctx.sources[0].startedAt! + 0.01,
    );
    player.end("a");
    vi.runAllTimers();
    expect(report).toHaveBeenCalledWith("a", "started");
    ctx.sources[0].onended?.();
    expect(report).not.toHaveBeenCalledWith("a", "drained");
    ctx.sources[1].onended?.();
    expect(report).toHaveBeenLastCalledWith("a", "drained");

    player.begin("b");
    player.push("b", 0, new Float32Array(10));
    player.push("b", 2, new Float32Array(10));
    expect(report).toHaveBeenLastCalledWith("b", "failed");
    player.push("b", 1, new Float32Array(10));
    expect(ctx.sources).toHaveLength(3);
  });

  it("does not report text-only outputs", () => {
    const report = vi.fn();
    const player = new PcmPlayer(fakePlayback(), report);
    player.begin("t");
    player.end("t");
    expect(report).not.toHaveBeenCalled();
    expect(player.active).toBe(false);
  });
});
