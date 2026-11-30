const { test } = require('node:test');
const assert = require('node:assert/strict');
const { DatabaseManager } = require('../database');

test('payout source query applies epoch, wallet and row limit in SQLite', async t => {
  const db = new DatabaseManager(':memory:');
  db.init();
  t.after(() => new Promise(resolve => db.getConnection().close(resolve)));
  for (let height = 1; height <= 5; height++) {
    await db.run("INSERT INTO blocks(height,hash,finder,timestamp,reward,status,paid,mode,payout_address) VALUES(?,?,?,?,?,'confirmed',0,'pool',?)",
      [height, `block${height}`, 'finder', 1, 10, height === 3 ? 'other' : 'wallet']);
  }
  const rows = await db.getUnpaidConfirmedBlocks({ minHeight: 1, payoutAddress: 'wallet', limit: 2 });
  assert.deepEqual(rows.map(r => r.height), [2, 4]);
  assert.equal((await db.getUnpaidConfirmedBlocks()).length, 5);
});

test('unsafe payout source query limits are rejected', () => {
  const method = DatabaseManager.prototype.getUnpaidConfirmedBlocks;
  assert.throws(() => method.call({}, { limit: 0 }), /Invalid payout block limit/);
  assert.throws(() => method.call({}, { minHeight: -1 }), /Invalid minimum payout height/);
});
