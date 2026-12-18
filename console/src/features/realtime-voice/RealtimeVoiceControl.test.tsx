import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test/common_setup";
import RealtimeVoiceControl from "./RealtimeVoiceControl";
import { FakeSocket, fakeMic, fakePlayback } from "./testFakes";

function deps(caps: { enabled: boolean; configured: boolean }) {
  const sockets: FakeSocket[] = [];
  const api = {
    capabilities: vi.fn(async () => caps),
    createSession: vi.fn(async () => ({ session_id: "s1", token: "t1" })),
    deleteSession: vi.fn(async () => undefined),
    streamUrl: (id: string) =>
      `ws://host/api/realtime-voice/sessions/${id}/stream`,
  };
  return {
    sockets,
    api,
    value: {
      api,
      openMic: async () => fakeMic(),
      createPlayback: () => fakePlayback(),
      createSocket: (url: string) => {
        const socket = new FakeSocket(url);
        sockets.push(socket);
        return socket as unknown as WebSocket;
      },
    },
  };
}

const entry = () =>
  screen.queryByRole("button", { name: "realtimeVoice.entry" });

describe("RealtimeVoiceControl", () => {
  it("stays hidden unless the voice plugin is enabled", async () => {
    const d = deps({ enabled: false, configured: true });
    renderWithProviders(
      <RealtimeVoiceControl
        agentId="a"
        chatId="c"
        onHistoryChanged={vi.fn()}
        deps={d.value}
      />,
    );
    await waitFor(() => expect(d.api.capabilities).toHaveBeenCalledWith("a"));
    expect(entry()).toBeNull();
  });

  it("does not create a blank chat when consent is cancelled", async () => {
    const d = deps({ enabled: true, configured: true });
    const prepareChat = vi.fn();
    d.value.openMic = vi.fn(async () => fakeMic());
    renderWithProviders(
      <RealtimeVoiceControl
        agentId="a"
        prepareChat={prepareChat}
        onHistoryChanged={vi.fn()}
        deps={d.value}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.entry" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "common.cancel" }),
    );
    expect(prepareChat).not.toHaveBeenCalled();
    expect(d.value.openMic).not.toHaveBeenCalled();
  });

  it("only creates a chat after consent and reuses the authorized mic", async () => {
    const d = deps({ enabled: true, configured: true });
    const mic = fakeMic();
    d.value.openMic = vi.fn(async () => mic);
    const pendingChat = {
      current: null as { id: string; mic: typeof mic } | null,
    };
    const prepareChat = vi.fn(async () => {
      pendingChat.current = { id: "fresh", mic };
    });
    const props = {
      agentId: "a",
      pendingChat,
      prepareChat,
      onHistoryChanged: vi.fn(),
      deps: d.value,
    };
    const view = renderWithProviders(<RealtimeVoiceControl {...props} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.entry" }),
    );
    expect(prepareChat).not.toHaveBeenCalled();
    expect(d.value.openMic).not.toHaveBeenCalled();
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.consentOk" }),
    );
    await waitFor(() => expect(prepareChat).toHaveBeenCalledWith(mic));
    expect(d.api.createSession).not.toHaveBeenCalled();
    view.rerender(<RealtimeVoiceControl {...props} chatId="fresh" />);
    await waitFor(() =>
      expect(d.api.createSession).toHaveBeenCalledWith("fresh", "a"),
    );
    expect(d.value.openMic).toHaveBeenCalledOnce();
    expect(pendingChat.current).toBeNull();
  });

  it("shows the DashScope notice, then runs a call with a confirmation card", async () => {
    const d = deps({ enabled: true, configured: true });
    const onHistoryChanged = vi.fn();
    const { unmount } = renderWithProviders(
      <RealtimeVoiceControl
        agentId="a"
        chatId="c"
        onHistoryChanged={onHistoryChanged}
        deps={d.value}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.entry" }),
    );
    expect(
      await screen.findByText("realtimeVoice.consentBody"),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "realtimeVoice.consentOk" }),
    );
    await waitFor(() => expect(d.sockets).toHaveLength(1));
    const socket = d.sockets[0];
    act(() => {
      socket.open();
      socket.receive({
        type: "ready",
        works: [{ id: 2, title: "后端检查", status: "running" }],
      });
      socket.receive({ type: "input.start", input_seq: 0 });
      socket.receive({ type: "input.end" });
      socket.receive({
        type: "proposal",
        command_id: "c1",
        input_seq: 0,
        transcript: "取消第二项",
        actions: [{ op: "cancel", target: 2 }],
      });
      socket.receive({ type: "history.changed" });
    });
    expect(screen.getByText("realtimeVoice.dataNotice")).toBeInTheDocument();
    expect(screen.getByText("取消第二项")).toBeInTheDocument();
    expect(
      screen.getByText("realtimeVoice.proposal.cancel 后端检查"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("realtimeVoice.proposal.scope"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("realtimeVoice.status.running"),
    ).toBeInTheDocument();
    expect(onHistoryChanged).toHaveBeenCalledOnce();

    fireEvent.click(
      screen.getByRole("button", { name: "realtimeVoice.proposal.confirm" }),
    );
    expect(socket.json()).toContainEqual({
      type: "confirm",
      command_id: "c1",
      input_seq: 0,
    });
    expect(
      screen.getByText("realtimeVoice.proposal.submitted"),
    ).toBeInTheDocument();

    act(() => socket.drop());
    expect(
      screen.getByText("realtimeVoice.failure.closed"),
    ).toBeInTheDocument();
    expect(screen.queryByText("取消第二项")).toBeNull();
    expect(
      screen.getByRole("button", { name: /realtimeVoice.reconnect/ }),
    ).toBeInTheDocument();

    unmount();
    expect(d.api.deleteSession).toHaveBeenCalledWith("s1", "a");
  });

  it("hangs up when the chat changes", async () => {
    const d = deps({ enabled: true, configured: true });
    const view = renderWithProviders(
      <RealtimeVoiceControl
        agentId="a"
        chatId="c1"
        onHistoryChanged={vi.fn()}
        deps={d.value}
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.entry" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "realtimeVoice.consentOk" }),
    );
    await waitFor(() => expect(d.sockets).toHaveLength(1));
    act(() => {
      d.sockets[0].open();
      d.sockets[0].receive({ type: "ready", works: [] });
    });
    view.rerender(
      <RealtimeVoiceControl
        agentId="a"
        chatId="c2"
        onHistoryChanged={vi.fn()}
        deps={d.value}
      />,
    );
    expect(d.sockets[0].json().pop()).toEqual({ type: "stop" });
    expect(d.sockets[0].closed).toBe(true);
    expect(
      screen.queryByRole("region", { name: "realtimeVoice.title" }),
    ).toBeNull();
  });
});
