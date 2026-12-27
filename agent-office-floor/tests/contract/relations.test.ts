import assert from 'node:assert/strict';
import test from 'node:test';
import { applyFloorUpdate, type FloorState } from '@pap/floor-contract';
import { FloorStore } from '@pap/openclaw-adapter';
import { normalizeSessionRow } from '../../packages/openclaw-adapter/src/normalization/session.ts';
import { linkSessionRelations } from '../../packages/openclaw-adapter/src/normalization/relations.ts';

const make = (row: Record<string, unknown> & { key: string }) => ({ row, agent: normalizeSessionRow(row, 'g', 100) });

test('visible child activity is separate from parent direct runs', () => {
  const parent = make({ key: 'parent', agentId: 'a', sessionId: 'p1', activeRunIds: [], hasActiveRun: false,
    childSessions: ['child'] });
  const child = make({ key: 'child', agentId: 'b', sessionId: 'c1', parentSessionKey: 'parent',
    activeRunIds: ['r'], hasActiveRun: true });
  const [p, c] = linkSessionRelations([parent, child]);
  assert.equal(p.work.status, 'idle');
  assert.deepEqual(p.relation.childIds, [c.id]);
  assert.equal(p.relation.runningVisibleChildren, 1);
  assert.equal(c.relation.parentId, p.id);
});

test('ambiguous raw keys and contradictory relation rows are not linked', () => {
  const p1 = make({ key: 'global', agentId: 'a', childSessions: ['child'] });
  const p2 = make({ key: 'global', agentId: 'b', childSessions: ['child'] });
  const child = make({ key: 'child', agentId: 'c', parentSessionKey: 'global' });
  const linked = linkSessionRelations([p1, p2, child]);
  assert.equal(linked[2].relation.parentId, null);
  assert.deepEqual(linked[0].relation.childIds, []);
  assert.deepEqual(linked[1].relation.childIds, []);
  const wrong = make({ key: 'other', agentId: 'd', parentSessionKey: 'global' });
  const unique = linkSessionRelations([p1, wrong]);
  assert.equal(unique[1].relation.parentId, null);
});

test('a child tied to an old parent instance is not attached after key reuse', () => {
  const parent = make({ key: 'parent', agentId: 'a', sessionId: 'new-instance',
    childSessions: ['child'] });
  const oldChild = make({ key: 'child', agentId: 'b', sessionId: 'child-instance',
    parentSessionKey: 'parent', parentSessionId: 'old-instance' });
  const [p, c] = linkSessionRelations([parent, oldChild]);
  assert.deepEqual(p.relation.childIds, []);
  assert.equal(c.relation.parentId, null);
  const currentChild = make({ ...oldChild.row, parentSessionId: 'new-instance' });
  const [currentParent, linked] = linkSessionRelations([parent, currentChild]);
  assert.deepEqual(currentParent.relation.childIds, [linked.id]);
  assert.equal(linked.relation.parentId, currentParent.id);
});


test('terminal, stale and removed children update the parent in the same browser patch', () => {
  const store = new FloorStore('relation');
  const entries = [
    make({ key: 'p', agentId: 'a', sessionId: 'p', childSessions: ['one', 'two'], activeRunIds: [] }),
    make({ key: 'one', agentId: 'b', sessionId: 'one', activeRunIds: ['r1','r2'], childSessions: ['leaf'] }),
    make({ key: 'two', agentId: 'c', sessionId: 'two', activeRunIds: ['r3'] }),
    make({ key: 'leaf', agentId: 'd', sessionId: 'leaf', activeRunIds: ['r4'] })
  ];
  const [p, one, two, leaf] = linkSessionRelations(entries);
  const messages: FloorState[] = [];
  const off = store.observe(update => messages.push(applyFloorUpdate(messages.at(-1) ?? null, update)));
  const count = () => {
    const client = messages.at(-1)!;
    assert.equal(client.revision, messages.length - 1);
    assert.deepEqual(client.agents[p.id], store.snapshot().agents[p.id]);
    assert.equal(client.agents[p.id].work.status, 'idle');
    return client.agents[p.id].relation.runningVisibleChildren;
  };
  store.replaceAgents([p, one, two, leaf], true);
  assert.equal(count(), 2);
  for (const [i, runId] of ['r1','r2'].entries()) {
    const before = messages.length;
    assert.ok(store.setRunTerminal(one.id, 'one', runId,
      { runId, result: 'success', message: null, endedAtMs: 200 }, i + 1, 200));
    assert.equal(messages.length, before + 1);
    assert.equal(count(), 2 - i);
  }
  store.markAgentStale(two.id);
  assert.equal(count(), 0);
  store.upsertAgent(two);
  assert.equal(count(), 1);
  store.replaceAgents([p, two], true);
  assert.equal(count(), 1);
  assert.deepEqual(messages.at(-1)!.agents[p.id].relation.childIds, [two.id]);
  assert.equal(messages.at(-1)!.agents[leaf.id], undefined);
  store.replaceAgents([two], true);
  assert.equal(messages.at(-1)!.agents[two.id].relation.parentId, null);
  off();
});
