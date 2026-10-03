import React, { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Textarea from '@cloudscape-design/components/textarea';
import { useI18n } from '../i18n';
import {
  AgentChatMessage, ChatDetails, MAX_MESSAGE_CHARS, TYPING_TTL_MS, canSend, initialState,
  isAgentTyping, isLive, reduce,
} from '../support/agentChatModel';
import type { AgentChatConnection } from '../support/connectChat';

/**
 * The chat with a HUMAN customer-service agent, beside the AI chat.
 *
 * Opened once the hand-off banner's click has started the Connect chat through the
 * admin API (or with the chat this tab already holds, after a reload). It connects
 * with amazon-connect-chatjs and renders whatever the agent and the user say. It is
 * labelled as a person on purpose, in the header and on every agent bubble: a user
 * must never mistake the agent for the AI, nor the AI for the agent.
 *
 * The AI chat stays usable the whole time; this is a side panel, not a mode.
 * State lives in support/agentChatModel.ts, which has the tests.
 */

const STORAGE_KEY = 'smarthome-agent-chat';
// An outgoing typing event at most this often while the user types.
const TYPING_SEND_EVERY_MS = 3000;

export function loadSavedAgentChat(): ChatDetails | null {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    const v = raw ? JSON.parse(raw) : null;
    return v && v.contactId && v.participantToken && v.participantId && v.region ? v : null;
  } catch {
    return null;
  }
}

export function saveAgentChat(details: ChatDetails | null) {
  try {
    // sessionStorage, not localStorage: the chat belongs to this tab, and the
    // token should not outlive it (ChatJS README, "Handle Browser Refresh").
    if (details) sessionStorage.setItem(STORAGE_KEY, JSON.stringify(details));
    else sessionStorage.removeItem(STORAGE_KEY);
  } catch { /* storage unavailable: the chat still works, it just won't survive a reload */ }
}

interface Props {
  /** From the hand-off route (the banner's click), or this tab's saved chat after a reload. */
  details: ChatDetails;
  /** The panel is closed (chat ended, or the user ended it). */
  onClose: () => void;
  /** The chat ended: the hand-off list has changed. */
  onChanged: () => void;
}

const HumanAgentPanel: React.FC<Props> = ({ details, onClose, onChanged }) => {
  const { t } = useI18n();
  const [state, dispatch] = useReducer(reduce, undefined, initialState);
  const [draft, setDraft] = useState('');
  const [, setTick] = useState(0);
  const connRef = useRef<AgentChatConnection | null>(null);
  const lastTypingSentRef = useRef(0);
  const localIdRef = useRef(0);
  const endRef = useRef<HTMLDivElement>(null);
  const ticketId = details.ticketId;

  // Connect once per contact. The hand-off itself was started by the banner's click
  // (an event, so React StrictMode's double effect cannot start it twice).
  useEffect(() => {
    let cancelled = false;
    dispatch({ type: 'start', ticketId: details.ticketId });
    dispatch({ type: 'started', contactId: details.contactId });
    (async () => {
      try {
        const { openCustomerChat } = await import(/* webpackChunkName: "connect-chat" */ '../support/connectChat');
        const conn = await openCustomerChat(details, {
          onItems: (items) => dispatch({ type: 'items', items }),
          onTyping: (role) => dispatch({ type: 'typing', role, now: Date.now() }),
          onEnded: () => dispatch({ type: 'ended' }),
          onConnectionLost: () => dispatch({ type: 'connectionLost' }),
          onConnectionRestored: () => dispatch({ type: 'connectionRestored' }),
          onBroken: (reason) => dispatch({ type: 'failed', error: reason }),
        });
        if (cancelled) return;
        connRef.current = conn;
        dispatch({ type: 'connected' });
      } catch (err: any) {
        if (cancelled) return;
        // A chat that cannot be joined is over; do not offer it again after a reload.
        saveAgentChat(null);
        dispatch({ type: 'failed', error: `${t('handoff.failed')}: ${err?.message || err}` });
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [details.contactId]);

  // The chat is over: forget it, and let the parent re-read the hand-offs (the
  // ticket is agent_closed now).
  useEffect(() => {
    if (state.phase === 'ended') {
      saveAgentChat(null);
      connRef.current = null;
      onChanged();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.phase]);

  // The typing indicator times out on its own.
  useEffect(() => {
    if (!state.agentTypingAt) return;
    const since = state.agentTypingAt;
    const timer = window.setTimeout(() => {
      dispatch({ type: 'typingExpired', since });
      setTick((n) => n + 1);
    }, TYPING_TTL_MS);
    return () => window.clearTimeout(timer);
  }, [state.agentTypingAt]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [state.messages.length, state.agentTypingAt]);

  const send = useCallback(async () => {
    const text = draft.trim().slice(0, MAX_MESSAGE_CHARS);
    const conn = connRef.current;
    if (!text || !conn || !canSend(state)) return;
    localIdRef.current += 1;
    const localId = `local-${localIdRef.current}`;
    dispatch({ type: 'send', localId, text, at: new Date().toISOString() });
    setDraft('');
    try {
      const { id, at } = await conn.send(text);
      dispatch({ type: 'sent', localId, id, at });
    } catch {
      dispatch({ type: 'sendFailed', localId });
    }
  }, [draft, state]);

  const onDraft = (value: string) => {
    setDraft(value);
    const now = Date.now();
    if (connRef.current && canSend(state) && now - lastTypingSentRef.current > TYPING_SEND_EVERY_MS) {
      lastTypingSentRef.current = now;
      connRef.current.sendTyping().catch(() => { /* typing is best-effort */ });
    }
  };

  const endAndClose = useCallback(async () => {
    if (isLive(state)) {
      if (!window.confirm(t('agentChat.confirmEnd'))) return;
      try {
        await connRef.current?.end();
      } catch { /* the chat is being left either way */ }
      dispatch({ type: 'ended', by: 'customer' });
    }
    saveAgentChat(null);
    onClose();
  }, [state, onClose, t]);

  const agentName = state.agentName || t('agentChat.defaultAgent');
  const statusLine = (() => {
    if (state.reconnecting) return <StatusIndicator type="loading">{t('agentChat.reconnecting')}</StatusIndicator>;
    switch (state.phase) {
      case 'starting': return <StatusIndicator type="loading">{t('agentChat.starting')}</StatusIndicator>;
      case 'connecting': return <StatusIndicator type="loading">{t('agentChat.connecting')}</StatusIndicator>;
      case 'waiting': return <StatusIndicator type="pending">{t('agentChat.waiting')}</StatusIndicator>;
      case 'joined': return <StatusIndicator type="success">{t('agentChat.joined').replace('{name}', agentName)}</StatusIndicator>;
      case 'ended': return (
        <StatusIndicator type="stopped">
          {state.endedBy === 'customer' ? t('agentChat.endedByYou')
            : state.endedBy === 'agent' ? t('agentChat.endedByAgent') : t('agentChat.ended')}
        </StatusIndicator>
      );
      case 'error': return <StatusIndicator type="error">{t('handoff.failed')}</StatusIndicator>;
      default: return null;
    }
  })();

  const renderMessage = (m: AgentChatMessage) => {
    if (m.notice) {
      const name = m.text || agentName;
      const text = m.notice === 'joined' ? t('agentChat.noticeJoined')
        : m.notice === 'left' ? t('agentChat.noticeLeft') : t('agentChat.noticeEnded');
      return (
        <div key={m.id} className="agent-chat-notice">{text.replace('{name}', name)}</div>
      );
    }
    const mine = m.role === 'customer';
    const label = m.role === 'agent'
      ? t('agentChat.agentLabel').replace('{name}', m.displayName || agentName)
      : m.role === 'system' ? t('agentChat.system') : t('agentChat.you');
    return (
      <div key={m.id} className={`message-row ${mine ? 'message-row-user' : 'message-row-agent'}`}>
        <div className={`message-bubble ${mine ? 'bubble-user' : 'bubble-agent bubble-human-agent'}`}>
          <div className="agent-chat-sender">{label}</div>
          {m.markdown ? (
            <div className="message-text message-markdown">
              <ReactMarkdown remarkPlugins={[remarkGfm]}>{m.text}</ReactMarkdown>
            </div>
          ) : (
            <div className="message-text">{m.text}</div>
          )}
          {m.pending && <div className="message-time">…</div>}
          {m.failed && <div className="message-time">{t('agentChat.sendFailed')}</div>}
        </div>
      </div>
    );
  };

  return (
    <div className="agent-chat-panel" role="complementary" aria-label={t('agentChat.title')}>
      <div className="agent-chat-header">
        <SpaceBetween size="xxs">
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Badge color="green">{t('agentChat.badge')}</Badge>
            <Box variant="h3" padding="n">{t('agentChat.title')}</Box>
          </SpaceBetween>
          <Box variant="small" color="text-body-secondary">{t('agentChat.subtitle')}</Box>
          <Box variant="small">
            {t('handoff.ticket').replace('{id}', ticketId)}
            {state.contactId ? ` · ${state.contactId.slice(0, 8)}` : ''}
          </Box>
          {statusLine}
        </SpaceBetween>
        <Button variant="icon" iconName="close" ariaLabel={isLive(state) ? t('agentChat.end') : t('agentChat.close')}
                onClick={() => void endAndClose()} />
      </div>
      {state.phase === 'error' && (
        <Box padding="s"><Alert type="error">{state.error}</Alert></Box>
      )}
      <div className="agent-chat-messages">
        {state.messages.map(renderMessage)}
        {isAgentTyping(state, Date.now()) && (
          <div className="agent-chat-notice">{t('agentChat.typing').replace('{name}', agentName)}</div>
        )}
        <div ref={endRef} />
      </div>
      <div className="agent-chat-input">
        {canSend(state) ? (
          <SpaceBetween size="xs">
            <div
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && (e.target as HTMLElement).tagName === 'TEXTAREA') {
                  e.preventDefault();
                  void send();
                }
              }}
            >
              <Textarea
                value={draft}
                onChange={({ detail }) => onDraft(detail.value)}
                placeholder={t('agentChat.placeholder')}
                rows={2}
              />
            </div>
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="primary" iconName="send" disabled={!draft.trim()} onClick={() => void send()}>
                {t('agentChat.send')}
              </Button>
              <Button onClick={() => void endAndClose()}>{t('agentChat.end')}</Button>
            </SpaceBetween>
          </SpaceBetween>
        ) : (
          <Button onClick={() => void endAndClose()}
                  disabled={state.phase === 'starting' || state.phase === 'connecting'}>
            {isLive(state) ? t('agentChat.end') : t('agentChat.close')}
          </Button>
        )}
      </div>
    </div>
  );
};

export default HumanAgentPanel;
