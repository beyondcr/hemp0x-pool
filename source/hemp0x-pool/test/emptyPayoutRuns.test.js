const { test } = require('node:test');
const assert = require('node:assert/strict');
const sqlite3 = require('sqlite3');
const path = require('node:path');
const { MigrationRunner } = require('../migrations');
const { PayoutLedger } = require('../payoutLedger');

async function fixture(t) {
  const db = new sqlite3.Database(':memory:');
  t.after(() => new Promise(resolve => db.close(resolve)));
  await new MigrationRunner(db, path.join(__dirname, '..', 'migrations')).applyMigrations();
  const ledger = new PayoutLedger(db);
  const run = await ledger.createRun();
  await ledger._run('UPDATE payout_runs SET created_at=? WHERE id=?', [Date.now() - 3600000, run.id]);
  return { ledger, run };
}

test('old strictly empty plans retire once, with no RPC or deletion', async t => {
  const { ledger, run } = await fixture(t);
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), [run.id]);
  assert.equal((await ledger.getRun(run.id)).status, 'replaced');
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
  const events = await ledger.getEventsForRun(run.id);
  assert.equal(events.filter(e => e.event_type === 'empty_plan_retired').length, 1);
});

test('recent empty plans remain protected while planning may be active', async t => {
  const { ledger, run } = await fixture(t);
  await ledger._run('UPDATE payout_runs SET created_at=? WHERE id=?', [Date.now(), run.id]);
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
});

test('a delayed planner cannot add financial records after empty-plan retirement', async t => {
  const { ledger, run } = await fixture(t);
  await ledger.retireEmptyPlannedRuns();
  await assert.rejects(ledger.createBlockCredit({ runId: run.id, height: 1, hash: 'late', finder: 'finder',
    rewardSats: 100, feeDeductedSats: 0, finderBonusSats: 20, remainderSats: 80, minerCount: 1 }), /no longer available/);
  assert.deepEqual(await ledger.getBlockCreditsForRun(run.id), []);
});

test('nonzero run metadata is never automatically retired', async t => {
  const { ledger, run } = await fixture(t);
  await ledger._run('UPDATE payout_runs SET net_amount_sats=1 WHERE id=?', [run.id]);
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
});

test('a source credit protects an incompletely constructed plan', async t => {
  const { ledger, run } = await fixture(t);
  await ledger.createBlockCredit({ runId: run.id, height: 1, hash: 'source', finder: 'finder',
    rewardSats: 100, feeDeductedSats: 0, finderBonusSats: 20, remainderSats: 80, minerCount: 1 });
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
});

test('a reserved source claim remains immutable even without other rows', async t => {
  const { ledger, run } = await fixture(t);
  await ledger._run("INSERT INTO payout_epochs(id,start_height,start_hash,wallet_address,created_at,active) VALUES(1,0,'start','wallet',0,1)");
  await ledger._run("INSERT INTO payout_source_claims(height,hash,run_id,epoch_id) VALUES(1,'claim',?,1)", [run.id]);
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
  assert.equal((await ledger._get('SELECT count(*) n FROM payout_source_claims')).n, 1);
});

test('any batch, including an ambiguous broadcast, prevents retirement', async t => {
  const { ledger, run } = await fixture(t);
  const batch = await ledger.createBatch({ runId: run.id, batchIndex: 0, totalAmountSats: 1, outputCount: 1 });
  await ledger.updateBatchStatus(batch.id, 'broadcast_unknown');
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
});

test('a live run lock protects an empty plan', async t => {
  const { ledger, run } = await fixture(t);
  await ledger._run('INSERT INTO process_locks(lock_name,locked_at,locked_by,expires_at) VALUES(?,?,?,?)',
    [`payout_run_${run.id}`, Date.now(), 'worker', Date.now() + 60000]);
  assert.deepEqual(await ledger.retireEmptyPlannedRuns(), []);
});
