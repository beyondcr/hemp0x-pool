const { test } = require('node:test');
const assert = require('node:assert/strict');
const { singleFlight } = require('../singleFlight');

test('overlapping ticks do not start or queue more work', async () => {
  let release;
  let calls = 0;
  const run = singleFlight(() => {
    calls++;
    return new Promise(resolve => { release = resolve; });
  });
  const pending = run();
  await Promise.all(Array.from({ length: 100 }, () => run()));
  assert.equal(calls, 1);
  release(42);
  assert.equal(await pending, 42);
  const next = run();
  assert.equal(calls, 2);
  release();
  await next;
});

test('work can resume after rejection', async () => {
  let calls = 0;
  const run = singleFlight(async () => {
    if (++calls === 1) throw new Error('RPC unavailable');
    return 'ready';
  });
  await assert.rejects(run(), /RPC unavailable/);
  assert.equal(await run(), 'ready');
});

test('synchronous failures release the gate and arguments are preserved', async () => {
  const owner = { value: 7 };
  let fail = true;
  const run = singleFlight(function (n) {
    if (fail) { fail = false; throw new Error('failed'); }
    return this.value + n;
  });
  await assert.rejects(run.call(owner, 2), /failed/);
  assert.equal(await run.call(owner, 2), 9);
});
