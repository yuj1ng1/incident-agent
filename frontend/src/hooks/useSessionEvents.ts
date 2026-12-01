import { useEffect, useRef, useState } from 'react';
import { streamSessionEvents, type SessionStreamPosition, type StreamConnection } from '../api/sessionEvents';
import type { SessionStatus, SessionStreamEvent } from '../api/types';

export function useSessionEvents(sessionId: string, token: string, enabled: boolean) {
  const [connection, setConnection] = useState<StreamConnection>({ phase: 'connecting' });
  const [events, setEvents] = useState<SessionStreamEvent[]>([]);
  const [snapshotRevision, setSnapshotRevision] = useState(0);
  const [connectionRevision, setConnectionRevision] = useState(0);
  const position = useRef<SessionStreamPosition>({ seenEventIds: new Set() });
  const status = useRef<SessionStatus | null>(null);
  const connectedBefore = useRef(false);

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const refresh = () => setSnapshotRevision(revision => revision + 1);
    const publishStatus = (next: SessionStatus) => {
      const changed = status.current !== next;
      status.current = next;
      return changed;
    };
    void streamSessionEvents(sessionId, {
      token,
      signal: controller.signal,
      position: position.current,
      onConnection: next => {
        setConnection(next);
        if (next.phase === 'connected') {
          if (connectedBefore.current) refresh();
          connectedBefore.current = true;
        }
      },
      onHeartbeat: event => { if (publishStatus(event.session_status)) refresh(); },
      onEvent: event => {
        setEvents(current => [...current, event]);
        if (publishStatus(event.session_status) || ['session_status_changed', 'checkpoint_saved',
          'command_processed', 'human_message_applied'].includes(event.event_type)
          || event.event_type.startsWith('human_request_')) refresh();
      },
    });
    return () => controller.abort();
  }, [connectionRevision, enabled, sessionId, token]);

  return {
    connection, events, snapshotRevision,
    reconnect: () => setConnectionRevision(value => value + 1),
  };
}
