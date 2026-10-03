/**
 * The customer side of an Amazon Connect chat, through amazon-connect-chatjs.
 *
 * Loaded on demand (`import('./connectChat')` from the panel): ChatJS bundles its own
 * Participant Service client and is ~300 KB, which nobody who never talks to a human
 * agent should download. Importing the package defines the global `connect`.
 *
 * ChatJS API used (README of amazon-connect-chatjs 5.x):
 *   connect.ChatSession.setGlobalConfig({ region, loggerConfig })
 *   connect.ChatSession.create({ chatDetails: { contactId, participantId,
 *       participantToken }, options: { region }, type: 'CUSTOMER', disableCSM })
 *   session.connect()                          CreateParticipantConnection + websocket
 *   session.onMessage / onTyping / onEnded / onConnectionEstablished /
 *     onConnectionLost / onConnectionBroken    the events the panel reacts to
 *   session.sendMessage({ contentType, message })
 *   session.sendEvent({ contentType: '…event.typing' })
 *   session.getTranscript({ scanDirection, sortOrder, maxResults })
 *   session.disconnectParticipant()            the customer ends the chat
 *
 * The participant token passed in came straight from the hand-off route; it is not
 * logged here.
 */
import 'amazon-connect-chatjs';
import type { ChatDetails, ConnectItem } from './agentChatModel';

export interface AgentChatCallbacks {
  onItems: (items: ConnectItem[]) => void;
  onTyping: (role: string | undefined) => void;
  onEnded: () => void;
  onConnectionLost: () => void;
  onConnectionRestored: () => void;
  onBroken: (reason: string) => void;
}

export interface AgentChatConnection {
  send: (text: string) => Promise<{ id?: string; at?: string }>;
  sendTyping: () => Promise<void>;
  end: () => Promise<void>;
}

const TYPING_EVENT = 'application/vnd.amazonaws.connect.event.typing';

async function transcript(session: connect.CustomerChatSession): Promise<ConnectItem[]> {
  const res = await session.getTranscript({
    scanDirection: 'BACKWARD', sortOrder: 'ASCENDING', maxResults: 100,
  });
  const data = (res && res.data) || undefined;
  return (data && Array.isArray(data.Transcript) ? data.Transcript : []) as ConnectItem[];
}

export async function openCustomerChat(
  details: ChatDetails,
  cb: AgentChatCallbacks,
): Promise<AgentChatConnection> {
  connect.ChatSession.setGlobalConfig({
    region: details.region,
    loggerConfig: { level: connect.ChatSession.LogLevel.WARN },
  });
  const session = connect.ChatSession.create({
    chatDetails: {
      contactId: details.contactId,
      participantId: details.participantId,
      participantToken: details.participantToken,
    },
    options: { region: details.region },
    type: 'CUSTOMER',
    disableCSM: true,
  });

  let established = false;
  session.onMessage((event) => cb.onItems([event.data as ConnectItem]));
  session.onTyping((event) => cb.onTyping(event.data && event.data.ParticipantRole));
  session.onEnded(() => cb.onEnded());
  session.onConnectionLost(() => cb.onConnectionLost());
  session.onConnectionBroken((event) => {
    const reason = (event as unknown as { data?: { Reason?: string } }).data?.Reason;
    cb.onBroken(reason || 'connection broken');
  });
  session.onConnectionEstablished(() => {
    // Re-read the transcript on every (re)connect: messages sent while the socket
    // was down are not replayed over it (README, "Messages Not Received During
    // Network Disconnection"). The first one also brings the opening message — the
    // ticket summary StartChatContact sent on the customer's behalf.
    if (established) cb.onConnectionRestored();
    established = true;
    transcript(session).then(cb.onItems).catch(() => { /* the socket still delivers */ });
  });

  const result = await session.connect();
  if (result && result.connectSuccess === false) throw new Error('could not connect to the agent chat');

  return {
    async send(text: string) {
      const res = await session.sendMessage({ contentType: 'text/plain', message: text });
      const data = (res && res.data) || undefined;
      return { id: data ? data.Id : undefined, at: data ? data.AbsoluteTime : undefined };
    },
    async sendTyping() {
      await session.sendEvent({ contentType: TYPING_EVENT });
    },
    async end() {
      await session.disconnectParticipant();
    },
  };
}
