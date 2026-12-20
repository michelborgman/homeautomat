'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { EventEmitter } = require('node:events');
const { execFileSync, spawnSync } = require('node:child_process');
const https = require('node:https');
const test = require('node:test');

const {
  EventDrivenObserver,
  certificateAuthority,
  endpointSettings,
  MAX_QUEUE_BYTES,
  postBatch,
} = require('../observer');

class MemorySettings {
  constructor(values = {}) {
    this.values = new Map(Object.entries(values));
  }

  get(key) {
    return this.values.get(key);
  }

  set(key, value) {
    this.values.set(key, structuredClone(value));
  }
}

class FakeDevice extends EventEmitter {
  constructor({ id, name, capabilities = [], values = {} }) {
    super();
    this.id = id;
    this.name = name;
    this.class = 'light';
    this.available = true;
    this.ready = true;
    this.zone = 'Living room';
    this.capabilities = [...capabilities];
    this.capabilitiesObj = Object.fromEntries(
      Object.entries(values).map(([key, value]) => [key, { value }]),
    );
    this.valueListeners = new Map();
  }

  makeCapabilityInstance(capabilityId, listener) {
    const listeners = this.valueListeners.get(capabilityId) || [];
    listeners.push(listener);
    this.valueListeners.set(capabilityId, listeners);
    return {
      destroy: () => {
        this.valueListeners.set(
          capabilityId,
          (this.valueListeners.get(capabilityId) || []).filter((item) => item !== listener),
        );
      },
    };
  }

  emitValue(capabilityId, value) {
    for (const listener of this.valueListeners.get(capabilityId) || []) listener(value);
  }

  update(properties) {
    Object.assign(this, properties);
    this.capabilitiesObj = Object.fromEntries(
      Object.entries(properties.values || {}).map(([key, value]) => [key, { value }]),
    );
    this.emit('update', properties);
  }
}

class FakeDevices extends EventEmitter {
  constructor(devices = {}) {
    super();
    this.inventory = devices;
    this.pendingSnapshot = null;
    this.snapshotCount = 0;
    this.connected = false;
    this.snapshotOptions = [];
  }

  async connect() {
    this.connected = true;
  }

  emit(event, ...args) {
    if ((event.startsWith('device.') || event.startsWith('capability.')) && !this.connected) {
      return false;
    }
    return super.emit(event, ...args);
  }

  async getDevices(options) {
    assert.equal(this.connected, true);
    this.snapshotOptions.push(options);
    this.snapshotCount += 1;
    if (this.pendingSnapshot) return this.pendingSnapshot;
    return { ...this.inventory };
  }
}

function fakeApi(devices, { connected = true } = {}) {
  return Object.assign(new EventEmitter(), {
    id: 'homey-test-id',
    devices,
    isConnected: () => connected,
    connect: async () => {},
  });
}

function configuredSettings(values = {}) {
  return new MemorySettings({
    piUrl: 'https://observer.example/api/v1/observer/events',
    senderSecret: 's'.repeat(48),
    ...values,
  });
}

async function waitFor(predicate, message = 'condition did not become true') {
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.fail(message);
}

test('startup snapshot captures current inventory and rapid capability events in sequence', async (t) => {
  const lamp = new FakeDevice({
    id: 'lamp-1',
    name: 'Lamp',
    capabilities: ['onoff'],
    values: { onoff: false },
  });
  const devices = new FakeDevices({ 'lamp-1': lamp });
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  await observer.start();
  assert.equal(devices.connected, true);
  assert.deepEqual(devices.snapshotOptions, [{ $cache: false }]);
  await waitFor(() => settings.get('observerOutbox').events.length === 0);
  lamp.emitValue('onoff', true);
  lamp.emitValue('onoff', false);
  lamp.emitValue('onoff', true);
  await waitFor(() => delivered.length >= 4);

  assert.equal(delivered[0].type, 'snapshot');
  assert.equal(delivered[0].data.kind, 'startup');
  assert.equal(delivered[0].data.devices[0].capabilities.onoff, false);
  assert.deepEqual(
    delivered.slice(1).map((event) => event.data.capabilities.onoff),
    [true, false, true],
  );
  assert.deepEqual(delivered.map((event) => event.sequence), [1, 2, 3, 4]);
});

test('device and capability discovery, removal, and an update during inventory snapshot stay ordered', async (t) => {
  const original = new FakeDevice({
    id: 'lamp-2',
    name: 'Old name',
    capabilities: ['onoff'],
    values: { onoff: false },
  });
  const devices = new FakeDevices({ 'lamp-2': original });
  let releaseSnapshot;
  devices.pendingSnapshot = new Promise((resolve) => {
    releaseSnapshot = resolve;
  });
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  const starting = observer.start();
  await waitFor(() => settings.get('observerOutbox')?.events[0]?.pending);
  original.update({ name: 'Updated during snapshot', capabilities: ['onoff', 'alarm'], values: { onoff: true } });
  devices.emit('device.update', original);
  releaseSnapshot({ 'lamp-2': new FakeDevice({
    id: 'lamp-2',
    name: 'Stale snapshot name',
    capabilities: ['onoff'],
    values: { onoff: false },
  }) });
  await starting;
  await waitFor(() => settings.get('observerOutbox').events.length === 0);

  devices.pendingSnapshot = null;
  const added = new FakeDevice({
    id: 'sensor-1',
    name: 'Sensor',
    capabilities: ['alarm'],
    values: { alarm: false },
  });
  devices.inventory['sensor-1'] = added;
  devices.emit('device.create', added);
  await waitFor(() => delivered.some((event) => event.type === 'device.upsert' && event.data.id === 'sensor-1'));

  added.update({ name: 'Updated sensor', capabilities: ['alarm'], values: { alarm: true } });
  await waitFor(() => delivered.some(
    (event) => event.data.id === 'sensor-1' && event.data.attributes?.name === 'Updated sensor',
  ));

  added.update({ capabilities: [], values: {} });
  devices.emit('device.update', added);
  await waitFor(() => delivered.some(
    (event) => event.data.id === 'sensor-1' && event.data.attributes?.capabilityIds.length === 0,
  ));

  devices.emit('device.delete', added);
  await waitFor(() => delivered.some((event) => event.type === 'device.remove' && event.data.id === 'sensor-1'));

  const initialSnapshot = delivered[0];
  assert.equal(initialSnapshot.data.devices[0].attributes.name, 'Updated during snapshot');
  assert.equal(initialSnapshot.data.devices[0].capabilities.onoff, true);
  assert.deepEqual(delivered.map((event) => event.sequence), delivered.map((_, index) => index + 1));
  const changed = delivered.find((event) => event.type === 'device.upsert' && event.data.id === 'sensor-1');
  assert.deepEqual(changed.data.attributes.capabilityIds, ['alarm']);
});

test('unacknowledged queue survives restart and lost acknowledgements replay stable IDs', async (t) => {
  const lamp = new FakeDevice({
    id: 'lamp-3',
    name: 'Lamp',
    capabilities: ['onoff'],
    values: { onoff: false },
  });
  const settings = configuredSettings();
  const devices = new FakeDevices({ 'lamp-3': lamp });
  const received = new Map();
  const calls = [];
  let first = true;
  const request = async ({ events }) => {
    calls.push(events.map((event) => event.event_id));
    for (const event of events) received.set(event.event_id, event);
    if (first) {
      first = false;
      throw new Error('receiver_timeout');
    }
    return events.map((event) => event.event_id);
  };
  const firstObserver = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request,
  });
  await firstObserver.start();
  await waitFor(() => calls.length === 1);
  assert.equal(received.size, 1);
  await firstObserver.stop();

  const restartedCalls = [];
  const restarted = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request: async ({ events }) => {
      restartedCalls.push(...events);
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => restarted.stop());
  await restarted.start();
  await waitFor(() => settings.get('observerOutbox').events.length === 0);
  assert.deepEqual(calls[0], [restartedCalls[0].event_id]);
  assert.equal(restartedCalls[0].sequence, 1);
  assert.equal(restartedCalls[0].type, 'snapshot');
  assert.equal(restartedCalls[1].sequence, 2);
  assert.equal(restartedCalls[1].type, 'snapshot');
});

test('documented manager capability and API reconnect events trigger reconciliation', async (t) => {
  const lamp = new FakeDevice({
    id: 'lamp-4',
    name: 'Lamp',
    capabilities: ['onoff'],
    values: { onoff: false },
  });
  const devices = new FakeDevices({ 'lamp-4': lamp });
  const api = fakeApi(devices);
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => api,
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  await observer.start();
  await waitFor(() => settings.get('observerOutbox').events.length === 0);
  devices.emit('capability.create', { id: 'test-capability' });
  await waitFor(() => delivered.filter((event) => event.type === 'snapshot').length === 2);
  api.emit('disconnect');
  api.emit('connect');
  api.emit('reconnect');
  await waitFor(() => delivered.filter((event) => event.type === 'snapshot').length === 3);

  assert.equal(delivered[1].data.kind, 'capability');
  assert.equal(delivered[2].data.kind, 'reconnect');
  assert.equal(settings.get('observerStatus').gap_count, 1);
  assert.deepEqual(devices.snapshotOptions, [
    { $cache: false }, { $cache: false }, { $cache: false },
  ]);
});

test('reconnect waits for restored subscriptions and unwatches missing devices', async (t) => {
  const lamp = new FakeDevice({
    id: 'removed-while-offline',
    name: 'Lamp',
    capabilities: ['onoff'],
    values: { onoff: false },
  });
  const devices = new FakeDevices({ [lamp.id]: lamp });
  const api = fakeApi(devices);
  let releaseReconnect;
  api.connect = () => new Promise((resolve) => { releaseReconnect = resolve; });
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => api,
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  await observer.start();
  await waitFor(() => delivered.length === 1);
  delete devices.inventory[lamp.id];
  api.emit('disconnect');
  api.emit('connect');
  assert.equal(devices.snapshotCount, 1);
  releaseReconnect();
  await waitFor(() => delivered.length === 2);
  assert.deepEqual(delivered[1].data.devices, []);
  assert.equal(lamp.valueListeners.get('onoff').length, 0);
  assert.equal(lamp.listenerCount('update'), 0);
});

test('a failed startup snapshot is retried without losing its sequence', async (t) => {
  const devices = new FakeDevices();
  const getDevices = devices.getDevices.bind(devices);
  let attempts = 0;
  devices.getDevices = async (options) => {
    attempts += 1;
    if (attempts === 1) throw new Error('temporary_inventory_failure');
    return getDevices(options);
  };
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  await observer.start();
  const pendingId = settings.get('observerOutbox').events[0].event_id;
  await waitFor(() => delivered.length === 1);
  assert.equal(attempts, 2);
  assert.equal(delivered[0].event_id, pendingId);
  assert.equal(delivered[0].sequence, 1);
  assert.equal(delivered[0].data.kind, 'startup');
});

test('queue overflow is persisted and surfaced instead of dropping an event', async () => {
  const settings = configuredSettings();
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(new FakeDevices()),
  });
  observer.state.source_id = 'homey-test-id';

  await assert.rejects(
    observer.enqueue('device.upsert', {
      id: 'large',
      attributes: { value: 'x'.repeat(MAX_QUEUE_BYTES) },
      capabilities: {},
    }),
    /queue_overflow/,
  );
  assert.equal(settings.get('observerOutbox').events.length, 0);
  assert.equal(settings.get('observerOutbox').overflow, true);
  assert.equal(settings.get('observerStatus').state, 'queue_overflow');
  await assert.rejects(observer.enqueue('device.upsert', { id: 'later' }), /queue_overflow_latched/);
  await observer.enqueueOverflowGap();
  assert.equal(settings.get('observerOutbox').events[0].type, 'gap');
  await observer.stop();
});

test('a snapshot larger than settings capacity becomes an explicit terminal gap', async (t) => {
  const hugeDevice = new FakeDevice({
    id: 'large-device',
    name: 'x'.repeat(MAX_QUEUE_BYTES),
    capabilities: [],
    values: {},
  });
  const devices = new FakeDevices({ 'large-device': hugeDevice });
  const settings = configuredSettings();
  const delivered = [];
  const observer = new EventDrivenObserver({
    settings,
    createApi: async () => fakeApi(devices),
    request: async ({ events }) => {
      delivered.push(...structuredClone(events));
      return events.map((event) => event.event_id);
    },
  });
  t.after(() => observer.stop());

  await observer.start();
  await waitFor(() => settings.get('observerOutbox').events.length === 0);
  assert.equal(delivered.length, 1);
  assert.equal(delivered[0].type, 'gap');
  assert.equal(delivered[0].data.reason, 'snapshot_exceeds_capacity');
  assert.equal(settings.get('observerOutbox').overflow, true);
  assert.equal(settings.get('observerStatus').state, 'queue_overflow');
  assert.equal(devices.snapshotCount, 1);
});

test('outbound delivery verifies a local HTTPS receiver and accepts only its exact ACK', {
  skip: spawnSync('openssl', ['version'], { stdio: 'ignore' }).status !== 0,
}, async (t) => {
  const runtimeDirectory = path.join(__dirname, '.runtime-tls');
  fs.mkdirSync(runtimeDirectory, { recursive: true, mode: 0o700 });
  const certificatePath = path.join(runtimeDirectory, 'receiver.crt');
  const keyPath = path.join(runtimeDirectory, 'receiver.key');
  t.after(() => fs.rmSync(runtimeDirectory, { recursive: true, force: true }));
  execFileSync('openssl', [
    'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
    '-keyout', keyPath, '-out', certificatePath,
    '-days', '1', '-subj', '/CN=127.0.0.1',
    '-addext', 'basicConstraints=critical,CA:TRUE',
    '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost',
  ], { stdio: 'ignore' });
  const certificate = fs.readFileSync(certificatePath, 'utf8');
  const key = fs.readFileSync(keyPath, 'utf8');
  const server = https.createServer({ cert: certificate, key }, (request, response) => {
    let body = '';
    request.setEncoding('utf8');
    request.on('data', (chunk) => { body += chunk; });
    request.on('end', () => {
      assert.equal(request.headers.authorization, `Bearer ${'s'.repeat(48)}`);
      const eventIds = JSON.parse(body).events.map((event) => event.event_id);
      response.writeHead(200, { 'Content-Type': 'application/json' });
      response.end(JSON.stringify({ acknowledged_event_ids: eventIds }));
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const url = new URL(`https://127.0.0.1:${server.address().port}/api/v1/observer/events`);
  const events = [{ event_id: 'stable-id' }];

  await assert.rejects(postBatch({
    url,
    token: 's'.repeat(48),
    events,
  }));
  const accepted = await postBatch({
    url,
    token: 's'.repeat(48),
    ca: certificateAuthority({ get: () => certificate }),
    events,
  });
  assert.deepEqual(accepted, ['stable-id']);
  assert.throws(
    () => endpointSettings({ get: () => 'http://127.0.0.1/api/v1/observer/events' }),
    /invalid_pi_url/,
  );
});
