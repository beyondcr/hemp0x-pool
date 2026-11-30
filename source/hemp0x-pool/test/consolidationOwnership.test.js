const { test } = require('node:test');
const assert = require('node:assert/strict');
const { ConsolidationExecutor } = require('../consolidationExecutor');
const { TEST_ADDRESSES } = require('./addressFixtures');

for (const ownership of [{ ismine: false }, { ismine: true, iswatchonly: true }, null]) {
  test(`consolidation rejects non-spendable destination ${JSON.stringify(ownership)}`, async () => {
    const calls = [];
    const executor = new ConsolidationExecutor({
      config: { consolidation: { destinationAddress: TEST_ADDRESSES.finderA } },
      rpc: async method => { calls.push(method); return ownership; },
    });
    const result = await executor._preflightLiveBroadcast({ batches: [] });
    assert.equal(result.error, 'destination_not_owned');
    assert.deepEqual(calls, ['validateaddress']);
  });
}

test('consolidation cannot substitute an external batch destination', async () => {
  const executor = new ConsolidationExecutor({
    config: { consolidation: { destinationAddress: TEST_ADDRESSES.finderA } },
    rpc: async () => { throw new Error('RPC must not be called'); },
  });
  const result = await executor._preflightLiveBroadcast({ batches: [{ destinationAddress: TEST_ADDRESSES.finderB }] });
  assert.equal(result.error, 'destination_mismatch');
});
