// Pure verdict for scripts/ui-reader-walk.mjs (unit-tested without a browser).
// Distinguishes: handler failure, a stall mid-book, an end whose position cannot be read, and the last page.
export const STUCK_LIMIT = 8;
export function verdict({ failures, last, stuck }) {
  const stalled = stuck >= STUCK_LIMIT;
  if (failures.length) return { code: 1, reason: `${failures.length} relocated handler failure(s)` };
  if (!stalled) return { code: 1, reason: `max turns reached before the end (position ${last || 'unknown'})` };
  const m = /^(\d+)%$/.exec(last);
  if (!m) return { code: 3, reason: 'position stopped changing but no percent is shown: end of book not confirmed' };
  if (Number(m[1]) >= 99) return { code: 0, reason: 'reached the last page' };
  return { code: 1, reason: `stalled mid-book at ${last}` };
}
