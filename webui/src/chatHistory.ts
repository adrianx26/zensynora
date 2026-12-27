import type { ChatMsg } from './api';

export type HistoryEvent =
  | { type: 'message' | 'stream_start' | 'message_updated'; message: ChatMsg }
  | { type: 'messages_deleted'; ids: number[] }
  | { type: 'cleared' }
  | { type: 'chunk'; id: number; text: string }
  | { type: 'stream_end'; id: number; text: string; meta: ChatMsg['meta'] }
  | { type: 'activity_message'; message: ChatMsg };

export function applyHistoryEvent(messages: ChatMsg[], event: HistoryEvent): ChatMsg[] {
  switch (event.type) {
    case 'message':
    case 'activity_message':
      return messages.some(m => m.id === event.message.id) ? messages : [...messages, event.message];
    case 'stream_start': {
      const message = { ...event.message, meta: { ...event.message.meta, streaming: true } };
      return messages.some(m => m.id === message.id)
        ? messages.map(m => m.id === message.id ? message : m) : [...messages, message];
    }
    case 'message_updated':
      return messages.map(m => m.id === event.message.id ? event.message : m);
    case 'messages_deleted':
      return messages.filter(m => !event.ids.includes(m.id));
    case 'cleared':
      return [];
    case 'chunk':
      return messages.map(m => m.id === event.id && m.meta.streaming ? { ...m, text: m.text + event.text } : m);
    case 'stream_end':
      return messages.map(m => m.id === event.id
        ? { ...m, text: event.text, meta: { ...event.meta, streaming: false } } : m);
  }
}

export function reconcileHistory(snapshot: ChatMsg[], events: HistoryEvent[], current: ChatMsg[] = []): ChatMsg[] {
  const replayed = events.reduce(applyHistoryEvent, snapshot);
  // The server stores only the final text, so an in-progress stream's
  // snapshot may be empty even though this client already saw its chunks.
  const liveById = new Map<number, ChatMsg>();
  for (const m of current) {
    if (m.meta.streaming) liveById.set(m.id, m);
  }
  if (liveById.size === 0) return replayed;
  return replayed.map(message => {
    if (!message.meta.streaming) return message;
    const live = liveById.get(message.id);
    return live ? { ...message, text: live.text } : message;
  });
}
