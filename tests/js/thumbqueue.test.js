// The ops Assets tab's thumbnail order (conjure/ops/static/thumbqueue.js), after PhotoBrowser's queue.rs tests.
const { test } = require('node:test');
const assert = require('node:assert');
const path = require('path');
const { pathToFileURL } = require('url');
const load = () => import(pathToFileURL(path.join(__dirname, '../../conjure/ops/static/thumbqueue.js')).href);

test('visible items come first, then below, then above', async () => {
  const { priorityOrder } = await load();
  assert.deepStrictEqual(priorityOrder(100, 10, 14, 3), [10, 11, 12, 13, 14, 15, 16, 9, 8, 7]);
});

test('order stops at the ends of the list', async () => {
  const { priorityOrder } = await load();
  assert.deepStrictEqual(priorityOrder(12, 1, 10, 4), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 0]);
  assert.deepStrictEqual(priorityOrder(5, 3, 99, 2), [3, 4, 2, 1]);
});

test('read ahead goes two below for each one above, after the urgent ones', async () => {
  const { readAhead } = await load();
  // urgent: 10..17 and 9..7 (10 items); then 17, 18, 6, 19, 20, 5 …
  assert.deepStrictEqual(readAhead(100, 10, 14, 3, 16), [17, 18, 6, 19, 20, 5]);
});

test('read ahead gives the other end the rest when one end runs out', async () => {
  const { readAhead } = await load();
  assert.deepStrictEqual(readAhead(20, 14, 18, 2, 100), [11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0]);
  assert.deepStrictEqual(readAhead(20, 0, 4, 2, 9), [6, 7, 8]);
});

test('each id is handed out once, and a new order drops what is no longer wanted', async () => {
  const { ThumbQueue } = await load();
  const q = new ThumbQueue();
  q.setOrder(['a', 'b', 'c']);
  assert.strictEqual(q.claim(), 'a');
  q.setOrder(['c', 'a', 'd']);                 // the view moved: b is gone, a is already busy
  assert.strictEqual(q.claim(), 'c');
  assert.strictEqual(q.claim(), 'd');
  assert.strictEqual(q.claim(), null);
  q.finish('a', false);
  q.setOrder(['a']);
  assert.strictEqual(q.claim(), null);         // a failure is not retried
  assert.ok(q.failed('a'));
  q.markDone('e'); q.setOrder(['e']);
  assert.strictEqual(q.claim(), null);         // already stored on the server
});
