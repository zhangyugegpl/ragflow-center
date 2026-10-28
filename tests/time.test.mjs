import test from 'node:test';
import assert from 'node:assert/strict';
import { formatTime } from '../src/utils.js';

test('UTC run timestamps display local time without a suffix or lost database microseconds', () => {
  assert.equal(formatTime('2026-10-26T01:48:57.062216+00:00'), '2026-10-26 09:48:57.062216');
  assert.equal(formatTime('2026-10-25T20:00:00.000001Z'), '2026-10-26 04:00:00.000001');
  assert.equal(formatTime('2026-10-25T16:00:00.999999Z'), '2026-10-26 00:00:00.999999');
});

test('already offset timestamps are converted once and retain their full fractional precision', () => {
  assert.equal(formatTime('2026-10-26T09:48:57.062216+08:00'), '2026-10-26 09:48:57.062216');
  assert.equal(formatTime('2026-10-26 01:48:57.123456789+00:00'), '2026-10-26 09:48:57.123456789');
  assert.equal(formatTime('2026-10-26T01:48:57Z'), '2026-10-26 09:48:57');
});

test('empty or invalid times are handled without fabricating a Beijing date', () => {
  for (const value of [null, undefined, '', '   ']) assert.equal(formatTime(value), '—');
  for (const value of ['not-a-time', '2026-02-30T01:48:57+00:00', '2026-10-26T25:48:57+00:00']) assert.equal(formatTime(value), value);
});

test('source date-time strings without an explicit offset remain unchanged', () => {
  for (const value of ['2026-10-26 09:48:57.062216', '2026-10-26T09:48:57.062216', '2026-10-26']) assert.equal(formatTime(value), value);
});
