import { request } from "../../api/request";
import { getApiUrl } from "../../api/config";

export interface RealtimeVoiceCapabilities {
  enabled: boolean;
  configured: boolean;
}

export interface RealtimeVoiceSession {
  session_id: string;
  token: string;
}

const agentHeader = (agentId: string) => ({ "X-Agent-Id": agentId });

export const realtimeVoiceApi = {
  capabilities: (agentId: string) =>
    request<RealtimeVoiceCapabilities>("/realtime-voice/capabilities", {
      headers: agentHeader(agentId),
    }),

  createSession: (chatId: string, agentId: string) =>
    request<RealtimeVoiceSession>("/realtime-voice/sessions", {
      method: "POST",
      headers: agentHeader(agentId),
      body: JSON.stringify({ chat_id: chatId }),
    }),

  deleteSession: (sessionId: string, agentId: string) =>
    request<void>(`/realtime-voice/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
      headers: agentHeader(agentId),
    }),

  /** WebSocket URL without credentials; the token goes in the first frame. */
  streamUrl: (sessionId: string) => {
    const url = new URL(
      getApiUrl(
        `/realtime-voice/sessions/${encodeURIComponent(sessionId)}/stream`,
      ),
      window.location.href,
    );
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  },
};
