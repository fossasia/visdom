// SPDX-License-Identifier: Apache-2.0

export const BOT = 'github-actions[bot]';
export const REMIND_MARKER = '<!-- screencast-reminder -->';
export const HOLD_MARKER = '<!-- screencast-on-hold -->';
const REQUEST_MARKER = '<!-- screencast-request -->';
const REQUEST_TEXT = 'Before we can review this pull request, please add a **short screencast video**';
const REQUEST_GRACE_MS = 10 * 60 * 1000;

export function requestBody(author, holdHours) {
  const days = Math.round(holdHours / 24);
  return [
    REQUEST_MARKER,
    `Hi @${author}, thanks for your contribution!`,
    '',
    `${REQUEST_TEXT} showing the change working (before and after where relevant). You can put it in the description or in a comment.`,
    '',
    `If no video is added within **${days} days**, the pull request is put on hold until one is added. Nothing is closed.`,
  ].join('\n');
}

export function screencastCycle(events, label) {
  // Timeline order distinguishes relabels and comments made in the same second.
  const start = events.findLastIndex(
    (e) => (e.event === 'labeled' || e.event === 'unlabeled') && e.label?.name === label,
  );
  if (start === -1 || events[start].event === 'unlabeled') return null;

  const eventsAfterLabel = events.slice(start + 1);
  const comments = eventsAfterLabel.filter(
    (e) => e.event === 'commented' && (e.user?.login ?? e.actor?.login) === BOT,
  );
  const request = comments.findIndex(
    (e) => e.body?.includes(REQUEST_MARKER) || e.body?.includes(REQUEST_TEXT),
  );
  const followups = request === -1 ? [] : comments.slice(request + 1);
  return {
    eventsAfterLabel,
    labelledAt: Date.parse(events[start].created_at),
    requestedAt: request === -1 ? null : Date.parse(comments[request].created_at),
    reminded: followups.some((e) => e.body?.includes(REMIND_MARKER)),
    held: followups.some((e) => e.body?.includes(HOLD_MARKER)),
  };
}

export function nextAction(cycle, now, remindHours, holdHours) {
  if (cycle.requestedAt === null) {
    // Give the immediate label-triggered job time to post before recovering.
    return now - cycle.labelledAt >= REQUEST_GRACE_MS ? 'request' : 'wait';
  }
  const hours = (now - cycle.requestedAt) / 3_600_000;
  if (cycle.held) return 'wait';
  if (hours >= holdHours) return 'hold';
  if (hours >= remindHours && !cycle.reminded) return 'remind';
  return 'wait';
}
