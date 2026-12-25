// SPDX-License-Identifier: Apache-2.0

import assert from 'node:assert/strict';
import test from 'node:test';
import { BOT, HOLD_MARKER, REMIND_MARKER, nextAction, requestBody, screencastCycle } from './screencast.mjs';

const label = 'needs-screencast';
const hour = 60 * 60 * 1000;
const start = Date.parse('2026-12-01T00:00:00Z');
const time = (ms) => new Date(start + ms).toISOString();
const labelled = { event: 'labeled', label: { name: label }, created_at: time(0) };
const unlabelled = { ...labelled, event: 'unlabeled' };
const comment = (body, ms = 0, login = BOT) => ({
  event: 'commented', body, created_at: time(ms), user: { login },
});
const request = comment(requestBody('alice', 168));
const action = (events, ms) => nextAction(screencastCycle(events, label), start + ms, 72, 168);

test('hourly recovery waits ten minutes and skips a request already posted by the trigger', () => {
  assert.equal(action([labelled], 10 * 60_000 - 1), 'wait');
  assert.equal(action([labelled], 10 * 60_000), 'request');
  assert.equal(action([labelled, request], 10 * 60_000), 'wait');
});

test('an old label without a request gets a full seven days from the first request', () => {
  const delay = 200 * hour;
  assert.equal(action([labelled], delay), 'request');
  const events = [labelled, comment(request.body, delay)];
  assert.match(request.body, /within \*\*7 days\*\*/);
  assert.equal(action(events, delay + 72 * hour - 1), 'wait');
  assert.equal(action(events, delay + 72 * hour), 'remind');
  events.push(comment(REMIND_MARKER, delay + 72 * hour));
  assert.equal(action(events, delay + 168 * hour - 1), 'wait');
  assert.equal(action(events, delay + 168 * hour), 'hold');
  events.push(comment(HOLD_MARKER, delay + 168 * hour));
  assert.equal(action(events, delay + 169 * hour), 'wait');
});

test('same-second relabels start a new cycle and old markers cannot suppress it', () => {
  const past = [labelled, request, comment(REMIND_MARKER), comment(HOLD_MARKER), unlabelled];
  assert.equal(screencastCycle(past, label), null);
  const events = [...past, labelled];
  assert.equal(action(events, hour), 'request');
  events.push(request);
  assert.equal(action(events, hour), 'wait');
  assert.equal(action(events, 72 * hour), 'remind');
  assert.equal(action(events, 168 * hour), 'hold');
});

test('only comments and reviews after the label belong to the cycle even in the same second', () => {
  const video = 'https://example.org/demo.mp4';
  const before = comment('https://example.org/old.mp4', 0, 'alice');
  const after = comment(video, 0, 'alice');
  const review = { event: 'reviewed', body: video, submitted_at: time(0), user: { login: 'alice' } };
  const events = [labelled, before, review, unlabelled, labelled, after, review];
  assert.deepEqual(screencastCycle(events, label).eventsAfterLabel, [after, review]);
});

test('recognizes pre-migration bot requests but ignores reminders and copied comments', () => {
  const legacy = 'Before we can review this pull request, please add a **short screencast video**';
  const reminder = comment(`${REMIND_MARKER}\nfriendly reminder: please add a **short screencast video**`);
  const events = [labelled, reminder, comment(request.body, 0, 'alice')];
  assert.equal(action(events, 200 * hour), 'request');
  events.push({ event: 'commented', actor: { login: BOT }, body: legacy, created_at: time(hour) });
  assert.equal(action(events, 73 * hour), 'remind');
});
