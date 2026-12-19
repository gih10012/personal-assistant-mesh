// A position in the owner's existing AMITA conversation. Each receiving device
// opens its own session. No remote session, draft, task input or action migrates.
export interface ContinuationPosition {
  meshId: string;
  panel: string;
  eventId: string;
  taskId: string;
}

interface PositionEnvelope extends ContinuationPosition {
  version: number;
  issued: number;
}

function validId(value: string): boolean {
  return typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,255}$/.test(value);
}

export function positionFor(meshId: string, panel: string, eventId: string, taskId: string): ContinuationPosition | null {
  if (!validId(meshId) || (panel !== 'chat' && panel !== 'tasks')) { return null; }
  const event = panel === 'chat' && validId(eventId) ? eventId : '';
  const task = panel === 'tasks' && validId(taskId) ? taskId : '';
  return { meshId: meshId, panel: panel, eventId: event, taskId: task };
}

export function encodePosition(position: ContinuationPosition, now: number): string {
  const wire: PositionEnvelope = { version: 1, issued: now, meshId: position.meshId, panel: position.panel,
    eventId: position.eventId, taskId: position.taskId };
  return JSON.stringify(wire);
}

export function decodePosition(raw: string, now: number): ContinuationPosition | null {
  if (typeof raw !== 'string' || raw.length > 1024) { return null; }
  try {
    const wire = JSON.parse(raw) as PositionEnvelope;
    if (Object.keys(wire).length !== 6 || wire.version !== 1 || !Number.isSafeInteger(wire.issued) ||
      wire.issued > now + 30000 || wire.issued < now - 300000) { return null; }
    const position = positionFor(wire.meshId, wire.panel, wire.eventId, wire.taskId);
    if (position === null || wire.eventId !== position.eventId || wire.taskId !== position.taskId) { return null; }
    return position;
  } catch (_) { return null; }
}
