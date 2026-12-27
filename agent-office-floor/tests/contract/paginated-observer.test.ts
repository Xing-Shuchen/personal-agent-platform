import assert from 'node:assert/strict';
import test from 'node:test';
import { FloorStore, GatewayObserver, floorId } from '@pap/openclaw-adapter';

test('observer keeps 100+ sessions across pages and prefers the newer overlapping row', async () => {
  const store = new FloorStore('e');
  const observer = new GatewayObserver({ gatewayId: 'g', gatewayUrl: 'ws://127.0.0.1:1', selectedAgentIds: ['a'] }, store);
  const rows = Array.from({ length: 101 }, (_, i) => ({
    key: `k${i}`, agentId: 'a', sessionId: `s${i}`, snapshotAt: 100,
    activeRunIds: [] as string[]
  }));
  const requests: object[] = [];
  const internal = observer as unknown as {
    client: { connected: boolean; stop(): void };
    requestRead(method: string, params: object): Promise<unknown>;
    scan(first: unknown): Promise<void>;
  };
  internal.client = { connected: true, stop() {} };
  internal.requestRead = async (_method, params) => {
    requests.push(params);
    return { sessions: [{ ...rows[99], snapshotAt: 200, activeRunIds: ['r99'] }, rows[100]], hasMore: false };
  };
  await internal.scan({ sessions: rows.slice(0, 100), hasMore: true, nextOffset: 100 });
  assert.deepEqual(requests, [{ limit: 100, offset: 100, includeLastMessage: false }]);
  assert.equal(Object.keys(store.snapshot().agents).length, 101);
  assert.deepEqual(store.snapshot().agents[floorId('g', 'a', 'k99')].work.activeRunIds, ['r99']);
  assert.equal(store.snapshot().agents[floorId('g', 'a', 'k100')].session.sessionId, 's100');

  internal.requestRead = async () => { throw new Error('page unavailable'); };
  await internal.scan({ sessions: rows.slice(0, 100), hasMore: true, nextOffset: 100 });
  assert.equal(Object.keys(store.snapshot().agents).length, 101);
  assert.equal(store.snapshot().connection.state, 'degraded');
  observer.stop();
});


test('each absence needs two complete lists and a returning session starts over', async () => {
  const store = new FloorStore('e');
  const observer = new GatewayObserver({ gatewayId: 'g', gatewayUrl: 'ws://127.0.0.1:1', selectedAgentIds: ['a'] }, store);
  const internal = observer as unknown as {
    client: { connected: boolean; stop(): void };
    scan(first: unknown): Promise<void>;
    queueScan(): void;
    requestRead(): Promise<never>;
  };
  internal.client = { connected: true, stop() {} };
  internal.queueScan = () => {};
  internal.requestRead = async () => { throw new Error('incomplete'); };
  let clock = 0;
  const scan = (keys: string[], hasMore = false) => internal.scan({ hasMore, nextOffset: 100,
    sessions: keys.map(key => ({ key, agentId: 'a', sessionId: key, activeRunIds: ['r'], snapshotAt: ++clock })) });
  const get = (key: string) => store.snapshot().agents[floorId('g', 'a', key)];
  try {
    await scan(['x', 'y', 'z']);
    await scan(['y', 'z']);
    assert.equal(get('x').freshness, 'stale');
    assert.equal(get('x').work.activeRunIds, null);
    await scan(['z'], true);
    assert.ok(get('x'));
    assert.equal(get('y').freshness, 'fresh');
    await scan(['z']);
    assert.equal(get('x'), undefined);
    assert.equal(get('y').freshness, 'stale');
    assert.equal(store.snapshot().connection.state, 'live');
    await scan(['y']);
    assert.equal(get('y').freshness, 'fresh');
    await scan([]);
    assert.equal(get('z'), undefined);
    assert.ok(get('y'));
    await scan([]);
    assert.deepEqual(store.snapshot().agents, {});
  } finally { observer.stop(); }
});
