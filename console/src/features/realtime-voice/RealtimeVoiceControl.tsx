import React, {
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, Tag, Tooltip, Typography } from "antd";
import { IconButton } from "@agentscope-ai/design";
import {
  AudioLines,
  Mic,
  MicOff,
  PhoneOff,
  RotateCw,
  VolumeX,
  X,
} from "lucide-react";
import { useAppMessage } from "../../hooks/useAppMessage";
import { realtimeVoiceApi, type RealtimeVoiceCapabilities } from "./api";
import { openMicCapture, type MicCapture } from "./audio";
import { isWorkActive, type ProposalAction, type Work } from "./protocol";
import { VoiceCall, type VoiceCallDeps, type VoiceState } from "./voiceCall";
import styles from "./RealtimeVoiceControl.module.less";

export interface RealtimeVoiceControlProps {
  agentId: string;
  /** Backend chat id of the open Chat; undefined on a new, unsaved chat. */
  chatId?: string;
  prepareChat?: (mic: MicCapture) => Promise<void>;
  pendingChat?: React.MutableRefObject<{ id: string; mic: MicCapture } | null>;
  /** Refresh the open Chat's history without touching a live text stream. */
  onHistoryChanged: () => void;
  /** Test seam for browser audio and sockets. */
  deps?: {
    api?: Partial<typeof realtimeVoiceApi>;
    openMic?: VoiceCallDeps["openMic"];
    createPlayback?: VoiceCallDeps["createPlayback"];
    createSocket?: VoiceCallDeps["createSocket"];
  };
}

const defaultDeps = {
  api: realtimeVoiceApi,
  openMic: openMicCapture,
  createPlayback: () => new AudioContext(),
  createSocket: (url: string) => new WebSocket(url),
};

/** Header entry for realtime voice. Renders nothing unless the plugin is on. */
const RealtimeVoiceControl: React.FC<RealtimeVoiceControlProps> = ({
  agentId,
  chatId,
  prepareChat,
  pendingChat,
  onHistoryChanged,
  deps,
}) => {
  const { t } = useTranslation();
  const { message, modal } = useAppMessage();
  const [caps, setCaps] = useState<RealtimeVoiceCapabilities | null>(null);
  const historyRef = useRef(onHistoryChanged);
  historyRef.current = onHistoryChanged;
  const depsRef = useRef(deps);
  depsRef.current = deps;

  useEffect(() => {
    let alive = true;
    setCaps(null);
    const capabilities =
      depsRef.current?.api?.capabilities ?? realtimeVoiceApi.capabilities;
    capabilities(agentId)
      .then((value) => {
        if (alive) setCaps(value);
      })
      .catch(() => {
        if (alive) setCaps({ enabled: false, configured: false });
      });
    return () => {
      alive = false;
    };
  }, [agentId]);

  // One call per Agent and Chat. Switching either hangs up the old call.
  const call = useMemo(
    () =>
      chatId
        ? new VoiceCall({
            ...defaultDeps,
            ...depsRef.current,
            api: { ...defaultDeps.api, ...depsRef.current?.api },
            chatId,
            agentId,
            onHistoryChanged: () => historyRef.current(),
          })
        : null,
    [agentId, chatId],
  );
  const dialog = useRef<{ destroy: () => void } | null>(null);
  useEffect(
    () => () => {
      dialog.current?.destroy();
      dialog.current = null;
      call?.hangup();
    },
    [call],
  );

  const start = React.useCallback(() => {
    if (!caps?.configured) {
      void message.warning(t("realtimeVoice.notConfigured"));
      return;
    }
    dialog.current = modal.confirm({
      title: t("realtimeVoice.consentTitle"),
      content: t("realtimeVoice.consentBody"),
      okText: t("realtimeVoice.consentOk"),
      cancelText: t("common.cancel"),
      onOk: async () => {
        if (call) {
          void call.connect();
          return;
        }
        if (!prepareChat) return;
        // Don't create a persistent chat until both permissions are granted.
        const consent = dialog.current;
        let mic: MicCapture;
        try {
          mic = await (depsRef.current?.openMic ?? openMicCapture)();
        } catch {
          void message.error(t("realtimeVoice.failure.microphone"));
          return;
        }
        if (!consent || consent !== dialog.current) {
          mic.close();
          return;
        }
        try {
          await prepareChat(mic);
        } catch (error) {
          mic.close();
          if (!(error instanceof DOMException && error.name === "AbortError"))
            void message.error(t("realtimeVoice.createFailed"));
        }
      },
      onCancel: () => {
        dialog.current = null;
      },
    });
  }, [call, caps, message, modal, prepareChat, t]);

  // The chat switch can remount this control. Consume the microphone once.
  useEffect(() => {
    if (
      caps &&
      call &&
      pendingChat?.current &&
      pendingChat.current.id === chatId
    ) {
      const { mic } = pendingChat.current;
      pendingChat.current = null;
      if (caps.enabled && caps.configured) void call.connect(mic);
      else mic.close();
    }
  }, [caps, call, chatId, pendingChat]);

  if (!caps?.enabled) return null;

  return call ? (
    <VoiceEntry call={call} onStart={start} />
  ) : (
    <EntryButton active={false} onClick={start} />
  );
};

const EntryButton: React.FC<{ active: boolean; onClick: () => void }> = ({
  active,
  onClick,
}) => {
  const { t } = useTranslation();
  const label = t(active ? "realtimeVoice.entryActive" : "realtimeVoice.entry");
  return (
    <Tooltip title={label} mouseEnterDelay={0.5}>
      <IconButton
        className={styles.entry}
        bordered={false}
        aria-label={label}
        aria-pressed={active}
        icon={<AudioLines size={17} strokeWidth={1.8} />}
        style={{
          width: 32,
          height: 32,
          padding: 0,
          ...(active ? { color: "var(--app-accent)" } : {}),
        }}
        onClick={onClick}
      />
    </Tooltip>
  );
};

const VoiceEntry: React.FC<{ call: VoiceCall; onStart: () => void }> = ({
  call,
  onStart,
}) => {
  const state = useSyncExternalStore(call.subscribe, call.getState);
  const active = state.phase !== "idle";
  return (
    <>
      <EntryButton
        active={active}
        onClick={active ? () => undefined : onStart}
      />
      {active &&
        createPortal(<VoicePanel call={call} state={state} />, document.body)}
    </>
  );
};

export const VoicePanel: React.FC<{ call: VoiceCall; state: VoiceState }> = ({
  call,
  state,
}) => {
  const { t } = useTranslation();
  const live = state.phase === "live";
  const statusText = state.userSpeaking
    ? t("realtimeVoice.userSpeaking")
    : state.speaking
    ? t("realtimeVoice.assistantSpeaking")
    : t(`realtimeVoice.phase.${state.phase}`);

  return (
    <section
      className={styles.panel}
      role="region"
      aria-label={t("realtimeVoice.title")}
    >
      <header className={styles.header}>
        <span
          className={styles.dot}
          data-phase={state.phase}
          data-active={state.userSpeaking || state.speaking}
        />
        <span className={styles.status} aria-live="polite">
          {statusText}
          {live && state.muted ? ` · ${t("realtimeVoice.muted")}` : ""}
        </span>
        <Tooltip
          title={t(state.muted ? "realtimeVoice.unmute" : "realtimeVoice.mute")}
        >
          <Button
            size="small"
            type="text"
            aria-label={t(
              state.muted ? "realtimeVoice.unmute" : "realtimeVoice.mute",
            )}
            aria-pressed={state.muted}
            disabled={!live}
            icon={state.muted ? <MicOff size={16} /> : <Mic size={16} />}
            onClick={() => call.toggleMute()}
          />
        </Tooltip>
        <Tooltip title={t("realtimeVoice.stopSpeaking")}>
          <Button
            size="small"
            type="text"
            aria-label={t("realtimeVoice.stopSpeaking")}
            disabled={!live || !state.speaking}
            icon={<VolumeX size={16} />}
            onClick={() => call.interrupt()}
          />
        </Tooltip>
        {state.phase === "disconnected" ? (
          <Tooltip title={t("realtimeVoice.close")}>
            <Button
              size="small"
              type="text"
              aria-label={t("realtimeVoice.close")}
              icon={<X size={16} />}
              onClick={() => call.hangup()}
            />
          </Tooltip>
        ) : (
          <Tooltip title={t("realtimeVoice.hangup")}>
            <Button
              size="small"
              type="text"
              danger
              aria-label={t("realtimeVoice.hangup")}
              icon={<PhoneOff size={16} />}
              onClick={() => call.hangup()}
            />
          </Tooltip>
        )}
      </header>
      <Typography.Text type="secondary" className={styles.dataNotice}>
        {t("realtimeVoice.dataNotice")}
      </Typography.Text>

      {state.phase === "disconnected" && (
        <Alert
          type="warning"
          showIcon
          message={t(`realtimeVoice.failure.${state.failure ?? "closed"}`)}
          description={state.failureDetail}
          action={
            <Button
              size="small"
              icon={<RotateCw size={14} />}
              onClick={() => void call.connect()}
            >
              {t("realtimeVoice.reconnect")}
            </Button>
          }
        />
      )}

      {state.notices.map((notice) => (
        <Alert
          key={notice.key}
          type={notice.kind === "error" ? "error" : "info"}
          showIcon
          closable
          message={notice.text}
          onClose={() => call.dismissNotice(notice.key)}
        />
      ))}

      <ProposalCard call={call} state={state} />

      <WorkList call={call} works={state.works} live={live} />

      {state.captions.length > 0 && (
        <ol className={styles.captions} aria-live="polite">
          {state.captions.map((c) => (
            <li key={c.key} data-role={c.role}>
              <strong>
                {t(
                  c.role === "user"
                    ? "realtimeVoice.you"
                    : "realtimeVoice.assistant",
                )}
              </strong>
              {c.text}
              {c.interrupted ? (
                <Tag className={styles.tag}>
                  {t("realtimeVoice.interrupted")}
                </Tag>
              ) : null}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
};

const ProposalCard: React.FC<{ call: VoiceCall; state: VoiceState }> = ({
  call,
  state,
}) => {
  const { t } = useTranslation();
  const { proposal } = state;
  if (!proposal) {
    return state.proposalExpired ? (
      <Alert
        type="info"
        showIcon
        message={t("realtimeVoice.proposal.expired")}
      />
    ) : null;
  }
  const describe = (action: ProposalAction) => {
    const work = state.works.find((w) => w.id === action.target);
    const head = t(`realtimeVoice.proposal.${action.op}`, {
      target: action.target ?? "?",
    });
    const name =
      action.op === "start"
        ? ""
        : work
        ? ` ${work.title}`
        : ` ${t("realtimeVoice.proposal.unknownTarget")}`;
    return { head: head + name, text: action.text };
  };
  const frozen = state.userSpeaking;
  return (
    <div
      className={styles.proposal}
      role="group"
      aria-label={t("realtimeVoice.proposal.title")}
    >
      <div className={styles.proposalTitle}>
        {t("realtimeVoice.proposal.title")}
      </div>
      <div className={styles.heard}>
        <span>{t("realtimeVoice.proposal.heard")}</span>
        <q>{proposal.transcript}</q>
      </div>
      <ol className={styles.actions}>
        {proposal.actions.map((action, index) => {
          const { head, text } = describe(action);
          return (
            <li key={index} data-op={action.op}>
              <strong>{head}</strong>
              {text ? <div>{text}</div> : null}
            </li>
          );
        })}
      </ol>
      <Typography.Text type="secondary">
        {t("realtimeVoice.proposal.scope")}
      </Typography.Text>
      {frozen && (
        <Typography.Text type="warning">
          {t("realtimeVoice.proposal.frozen")}
        </Typography.Text>
      )}
      {state.proposalSubmitted ? (
        <Typography.Text type="secondary">
          {t("realtimeVoice.proposal.submitted")}
        </Typography.Text>
      ) : (
        <div className={styles.proposalButtons}>
          <Button size="small" onClick={() => call.dismiss()}>
            {t("realtimeVoice.proposal.dismiss")}
          </Button>
          <Button
            size="small"
            type="primary"
            disabled={frozen || state.phase !== "live"}
            onClick={() => call.confirm()}
          >
            {t("realtimeVoice.proposal.confirm")}
          </Button>
        </div>
      )}
    </div>
  );
};

const WorkList: React.FC<{ call: VoiceCall; works: Work[]; live: boolean }> = ({
  call,
  works,
  live,
}) => {
  const { t } = useTranslation();
  return (
    <div className={styles.works}>
      <div className={styles.sectionTitle}>{t("realtimeVoice.works")}</div>
      {works.length === 0 ? (
        <Typography.Text type="secondary">
          {t("realtimeVoice.noWorks")}
        </Typography.Text>
      ) : (
        <ul>
          {works.map((work) => (
            <li key={work.id}>
              <div className={styles.workHead}>
                <span className={styles.workTitle}>
                  #{work.id} {work.title}
                </span>
                <Tag
                  className={styles.tag}
                  color={
                    work.status === "completed"
                      ? "success"
                      : work.status === "failed"
                      ? "error"
                      : work.status === "running"
                      ? "processing"
                      : "default"
                  }
                >
                  {t(`realtimeVoice.status.${work.status}`)}
                </Tag>
                {isWorkActive(work) && (
                  <Tooltip title={t("realtimeVoice.cancelWorkHint")}>
                    <Button
                      size="small"
                      type="link"
                      disabled={!live}
                      onClick={() => call.requestCancel(work.id)}
                    >
                      {t("realtimeVoice.cancelWork")}
                    </Button>
                  </Tooltip>
                )}
              </div>
              {work.result ? (
                <Typography.Paragraph
                  className={styles.result}
                  ellipsis={{ rows: 3, expandable: true }}
                >
                  {work.result}
                </Typography.Paragraph>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
};

export default RealtimeVoiceControl;
