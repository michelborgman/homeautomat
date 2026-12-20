'use strict';

const crypto = require('node:crypto');
const https = require('node:https');
const { URL } = require('node:url');
const { X509Certificate } = require('node:crypto');

const STATE_KEY = 'observerOutbox';
const STATUS_KEY = 'observerStatus';
const MAX_QUEUE_BYTES = 512 * 1024;
const MAX_QUEUE_EVENTS = 2048;
const BATCH_SIZE = 50;
const ENDPOINT_PATH = '/api/v1/observer/events';

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function safeValue(value) {
  const active = new Set();
  const validate = (item) => {
    if (
      item === null ||
      typeof item === 'string' ||
      typeof item === 'boolean'
    ) return;
    if (typeof item === 'number') {
      if (!Number.isFinite(item)) throw new Error('unsupported_value');
      return;
    }
    if (typeof item !== 'object' || active.has(item)) {
      throw new Error('unsupported_value');
    }
    if (Array.isArray(item)) {
      active.add(item);
      for (const nested of item) validate(nested);
      active.delete(item);
      return;
    }
    if (Object.getPrototypeOf(item) !== Object.prototype && Object.getPrototypeOf(item) !== null) {
      throw new Error('unsupported_value');
    }
    active.add(item);
    for (const [key, nested] of Object.entries(item)) {
      if (!key || nested === undefined) throw new Error('unsupported_value');
      validate(nested);
    }
    active.delete(item);
  };
  validate(value);
  const json = JSON.stringify(value);
  if (json === undefined) throw new Error('unsupported_value');
  return JSON.parse(json);
}

function normalizeDevice(device) {
  if (!device || typeof device.id !== 'string' || !device.id) {
    throw new Error('invalid_device');
  }
  const attributes = {};
  for (const key of [
    'id',
    'name',
    'class',
    'available',
    'ready',
    'zone',
    'virtualClass',
    'lastSeenAt',
    'repair',
    'warningMessage',
    'unavailableMessage',
    'uiIndicator',
    'flags',
    'uri',
  ]) {
    if (device[key] !== undefined) attributes[key] = safeValue(device[key]);
  }
  if (
    !Array.isArray(device.capabilities) ||
    device.capabilities.some((id) => typeof id !== 'string' || !id)
  ) {
    throw new Error('invalid_device_capabilities');
  }
  const capabilityIds = [...new Set(device.capabilities)];
  attributes.capabilityIds = capabilityIds.sort();

  if (!isObject(device.capabilitiesObj)) {
    throw new Error('invalid_device_capabilities');
  }
  const capabilities = {};
  for (const [id, capability] of Object.entries(device.capabilitiesObj)) {
    if (!id || !isObject(capability)) throw new Error('invalid_device_capabilities');
    if (Object.hasOwn(capability, 'value')) {
      capabilities[id] = safeValue(capability.value);
    }
  }
  return { id: device.id, attributes, capabilities };
}

function equal(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function endpointSettings(settings) {
  const endpoint = settings.get('piUrl');
  if (typeof endpoint !== 'string' || !endpoint.trim()) {
    throw new Error('pi_url_not_configured');
  }
  const url = new URL(endpoint);
  if (
    url.protocol !== 'https:' ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    url.pathname !== ENDPOINT_PATH
  ) {
    throw new Error('invalid_pi_url');
  }
  return url;
}

function certificateAuthority(settings) {
  const value = settings.get('trustedCa');
  if (value === undefined || value === null || value === '') return undefined;
  if (typeof value !== 'string' || value.length > 64 * 1024) {
    throw new Error('invalid_trusted_ca');
  }
  const certificate = new X509Certificate(value);
  if (!certificate.ca) throw new Error('invalid_trusted_ca');
  return value;
}

function postBatch({ url, token, ca, events, timeoutMs = 10000 }) {
  return new Promise((resolve, reject) => {
    const body = Buffer.from(JSON.stringify({ events }));
    const req = https.request(
      url,
      {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          'Content-Length': body.length,
        },
        ca,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks = [];
        let size = 0;
        res.on('data', (chunk) => {
          size += chunk.length;
          if (size > 64 * 1024) {
            req.destroy(new Error('invalid_acknowledgement'));
            return;
          }
          chunks.push(chunk);
        });
        res.on('end', () => {
          if (res.statusCode < 200 || res.statusCode >= 300) {
            reject(new Error(`receiver_http_${res.statusCode}`));
            return;
          }
          let response;
          try {
            response = JSON.parse(Buffer.concat(chunks).toString('utf8'));
          } catch {
            reject(new Error('invalid_acknowledgement'));
            return;
          }
          const expected = events.map((event) => event.event_id);
          if (
            !response ||
            !Array.isArray(response.acknowledged_event_ids) ||
            !equal(response.acknowledged_event_ids, expected)
          ) {
            reject(new Error('invalid_acknowledgement'));
            return;
          }
          resolve(expected);
        });
      },
    );
    req.on('timeout', () => req.destroy(new Error('receiver_timeout')));
    req.on('error', (error) => reject(error));
    req.end(body);
  });
}

class EventDrivenObserver {
  constructor({ settings, createApi, log = () => {}, request = postBatch }) {
    this.settings = settings;
    this.createApi = createApi;
    this.log = log;
    this.request = request;
    this.api = null;
    this.devicesApi = null;
    this.deviceStates = new Map();
    this.deviceEpoch = new Map();
    this.mutationEpoch = 0;
    this.capabilityInstances = new Map();
    this.deviceListeners = new Map();
    this.mutation = Promise.resolve();
    this.snapshotPromise = null;
    this.snapshotRetryTimer = null;
    this.snapshotRetryCount = 0;
    this.retryTimer = null;
    this.retryCount = 0;
    this.stopped = false;
    this.connected = false;
    this.starting = false;
    this.reconnecting = false;
    this.bound = [];
    this.state = this.loadState();
  }

  loadState() {
    const saved = this.settings.get(STATE_KEY);
    if (saved === undefined || saved === null) {
      return {
        source_id: null,
        next_sequence: 1,
        events: [],
        gap_count: 0,
        overflow: false,
        overflow_reason: null,
      };
    }
    if (
      !isObject(saved) ||
      typeof saved.source_id !== 'string' ||
      !Number.isSafeInteger(saved.next_sequence) ||
      saved.next_sequence < 1 ||
      !Array.isArray(saved.events) ||
      saved.events.length > MAX_QUEUE_EVENTS ||
      saved.events.some((event, index) => (
        !isObject(event) ||
        typeof event.event_id !== 'string' ||
        event.source_id !== saved.source_id ||
        event.homey_id !== saved.source_id ||
        !Number.isSafeInteger(event.sequence) ||
        (index > 0 && event.sequence !== saved.events[index - 1].sequence + 1) ||
        !['snapshot', 'device.upsert', 'device.remove', 'gap'].includes(event.type) ||
        (event.pending === true && event.type !== 'snapshot')
      )) ||
      (saved.events.length > 0 &&
        saved.next_sequence <= saved.events[saved.events.length - 1].sequence)
    ) {
      throw new Error('invalid_persisted_outbox');
    }
    if (Buffer.byteLength(JSON.stringify(saved)) > MAX_QUEUE_BYTES) {
      throw new Error('persisted_outbox_exceeds_capacity');
    }
    return {
      source_id: saved.source_id,
      next_sequence: saved.next_sequence,
      events: saved.events,
      gap_count: Number.isSafeInteger(saved.gap_count) ? saved.gap_count : 0,
      overflow: saved.overflow === true,
      overflow_reason: typeof saved.overflow_reason === 'string'
        ? saved.overflow_reason
        : null,
    };
  }

  serialize(operation) {
    const result = this.mutation.then(operation);
    this.mutation = result.catch((error) => {
      this.reportFailure(error);
    });
    return result;
  }

  async persistState(next) {
    const serialized = JSON.stringify(next);
    const bytes = Buffer.byteLength(serialized);
    if (bytes > MAX_QUEUE_BYTES || next.events.length > MAX_QUEUE_EVENTS) {
      const tooLargeSnapshot = this.state.events.some((event) => (
        event.type === 'snapshot' &&
        event.pending === true &&
        next.events.some((candidate) => (
          candidate.event_id === event.event_id &&
          candidate.type === 'snapshot' &&
          candidate.pending !== true
        ))
      ));
      const overflowState = {
        ...this.state,
        events: tooLargeSnapshot
          ? this.state.events.map((event) => (
            event.type === 'snapshot' && event.pending === true
              ? {
                event_id: event.event_id,
                source_id: event.source_id,
                sequence: event.sequence,
                homey_id: event.homey_id,
                occurred_at: new Date().toISOString(),
                type: 'gap',
                data: { reason: 'snapshot_exceeds_capacity' },
              }
              : event
          ))
          : this.state.events,
        overflow: true,
        overflow_reason: tooLargeSnapshot
          ? 'snapshot_exceeds_capacity'
          : (this.state.overflow_reason || 'outbox_overflow'),
        gap_count: this.state.gap_count + 1,
      };
      this.settings.set(STATE_KEY, overflowState);
      this.state = overflowState;
      this.writeStatus('queue_overflow', 'queue_capacity_exceeded');
      throw new Error('queue_overflow');
    }
    this.settings.set(STATE_KEY, next);
    this.state = next;
    this.writeStatus(undefined, undefined, next.events.at(-1)?.occurred_at);
  }

  writeStatus(state, error, lastEventAt) {
    let bytes = 0;
    try {
      bytes = Buffer.byteLength(JSON.stringify(this.state));
    } catch {
      bytes = 0;
    }
    const previous = this.settings.get(STATUS_KEY) || {};
    this.settings.set(STATUS_KEY, {
      state: state || (
        this.state.overflow
          ? 'queue_overflow'
          : (this.connected ? 'connected' : 'disconnected')
      ),
      error: error || null,
      queued_events: this.state.events.length,
      queue_bytes: bytes,
      overflow: this.state.overflow,
      gap_count: this.state.gap_count,
      last_acknowledged_at: previous.last_acknowledged_at || null,
      last_event_at: lastEventAt || previous.last_event_at || null,
    });
  }

  reportFailure(error) {
    const code = error && typeof error.message === 'string'
      ? error.message.replace(/[^a-z0-9_:-]/gi, '_').slice(0, 80)
      : 'observer_error';
    this.log(`Observer operation failed (${code}).`);
    this.writeStatus(
      code.startsWith('queue_overflow') ? 'queue_overflow' : 'error',
      code,
    );
  }

  async start() {
    this.stopped = false;
    this.starting = true;
    try {
      this.api = await this.createApi();
      if (typeof this.api.id !== 'string' || !this.api.id) {
        throw new Error('homey_identity_unavailable');
      }
      if (this.state.source_id && this.state.source_id !== this.api.id) {
        throw new Error('homey_identity_changed');
      }
      this.state.source_id = this.api.id;
      await this.serialize(async () => this.persistState({ ...this.state }));
      this.devicesApi = this.api.devices;
      this.bindApiEvents();
      this.bindDeviceManagerEvents();
      await this.devicesApi.connect();
      this.connected = typeof this.api.isConnected === 'function'
        ? this.api.isConnected()
        : true;
      this.starting = false;
      const hasPendingSnapshot = this.state.events.some(
        (event) => event.type === 'snapshot' && event.pending,
      );
      if (!this.state.overflow || hasPendingSnapshot) {
        try {
          await this.reconcile('startup');
        } catch (error) {
          this.reportFailure(error);
          this.scheduleSnapshotRetry('startup');
        }
      }
      this.scheduleDrain(0);
    } catch (error) {
      this.starting = false;
      this.reportFailure(error);
      throw error;
    }
  }

  bindApiEvents() {
    const onConnect = () => {
      if (this.starting || this.connected || this.reconnecting) return;
      this.reconnecting = true;
      this.writeStatus('reconciling');
      this.api.connect()
        .then(() => {
          if (this.stopped || !this.api.isConnected()) return;
          this.connected = true;
          return this.reconcile('reconnect')
            .then(() => this.scheduleDrain(0))
            .catch((error) => {
              this.reportFailure(error);
              this.scheduleSnapshotRetry('reconnect');
            });
        })
        .catch((error) => this.reportFailure(error))
        .finally(() => { this.reconnecting = false; });
    };
    const onDisconnect = () => {
      this.connected = false;
      this.state.gap_count += 1;
      this.serialize(async () => this.persistState({ ...this.state }));
      this.writeStatus('disconnected', 'homey_disconnected');
    };
    this.api.on('connect', onConnect);
    this.api.on('disconnect', onDisconnect);
    this.api.on('reconnect', onConnect);
    this.bound.push([this.api, 'connect', onConnect]);
    this.bound.push([this.api, 'disconnect', onDisconnect]);
    this.bound.push([this.api, 'reconnect', onConnect]);
  }

  bindDeviceManagerEvents() {
    const onCreate = (device) => this.handleUpsert(device);
    const onUpdate = (device) => this.handleUpsert(device);
    const onDelete = (device) => this.handleRemoval(device);
    this.devicesApi.on('device.create', onCreate);
    this.devicesApi.on('device.update', onUpdate);
    this.devicesApi.on('device.delete', onDelete);
    this.bound.push(
      [this.devicesApi, 'device.create', onCreate],
      [this.devicesApi, 'device.update', onUpdate],
      [this.devicesApi, 'device.delete', onDelete],
    );
    for (const event of ['capability.create', 'capability.update', 'capability.delete']) {
      const listener = () => {
        this.reconcile('capability').then(() => this.scheduleDrain(0)).catch((error) => {
          this.reportFailure(error);
          this.scheduleSnapshotRetry('capability');
        });
      };
      this.devicesApi.on(event, listener);
      this.bound.push([this.devicesApi, event, listener]);
    }
  }

  async reconcile(kind) {
    if (this.snapshotPromise) return this.snapshotPromise;
    this.snapshotPromise = (async () => {
      let placeholder = this.state.events.find(
        (event) => event.type === 'snapshot' && event.pending,
      );
      if (!placeholder) {
        placeholder = await this.enqueue('snapshot', {
          kind,
          devices: [],
        }, true);
      }
      const snapshotEpoch = this.mutationEpoch;
      const inventory = await this.devicesApi.getDevices({ $cache: false });
      if (!isObject(inventory)) throw new Error('invalid_inventory');
      const statesById = new Map();
      for (const device of Object.values(inventory)) {
        const id = device && device.id;
        if (typeof id !== 'string' || !id) throw new Error('invalid_device');
        if ((this.deviceEpoch.get(id) || 0) > snapshotEpoch) {
          const current = this.deviceStates.get(id);
          if (current) statesById.set(id, current);
          continue;
        }
        const state = normalizeDevice(device);
        statesById.set(state.id, state);
        this.deviceStates.set(state.id, state);
        this.deviceEpoch.set(state.id, snapshotEpoch);
        this.watchDevice(device);
      }
      for (const [id, state] of this.deviceStates) {
        if ((this.deviceEpoch.get(id) || 0) > snapshotEpoch) {
          statesById.set(id, state);
        } else if (!statesById.has(id)) {
          this.unwatchDevice(id);
          this.deviceStates.delete(id);
          this.deviceEpoch.delete(id);
        }
      }
      const states = [...statesById.values()];
      states.sort((left, right) => left.id.localeCompare(right.id));
      await this.serialize(async () => {
        const events = this.state.events.map((event) => {
          if (event.event_id !== placeholder.event_id) return event;
          return {
            ...event,
            data: { kind: placeholder.data.kind || kind, devices: states },
            pending: false,
          };
        });
        if (!events.some((event) => event.event_id === placeholder.event_id)) {
          throw new Error('snapshot_placeholder_missing');
        }
        await this.persistState({ ...this.state, events });
      });
      if (this.snapshotRetryTimer) clearTimeout(this.snapshotRetryTimer);
      this.snapshotRetryTimer = null;
      this.snapshotRetryCount = 0;
    })();
    try {
      return await this.snapshotPromise;
    } finally {
      this.snapshotPromise = null;
    }
  }

  scheduleSnapshotRetry(kind) {
    if (this.stopped || this.state.overflow || this.snapshotRetryTimer) return;
    const delay = Math.min(1000 * (2 ** Math.min(this.snapshotRetryCount, 8)), 300000);
    this.snapshotRetryCount += 1;
    this.snapshotRetryTimer = setTimeout(() => {
      this.snapshotRetryTimer = null;
      this.reconcile(kind)
        .then(() => {
          this.snapshotRetryCount = 0;
          this.scheduleDrain(0);
        })
        .catch((error) => {
          this.reportFailure(error);
          this.scheduleSnapshotRetry(kind);
        });
    }, delay);
  }

  watchDevice(device) {
    const deviceId = device.id;
    if (!deviceId) return;
    const currentCapabilities = new Set(
      Array.isArray(device.capabilities) ? device.capabilities : [],
    );
    const existing = this.capabilityInstances.get(deviceId) || new Map();
    for (const [capabilityId, instance] of existing) {
      if (!currentCapabilities.has(capabilityId)) {
        instance.destroy();
        existing.delete(capabilityId);
      }
    }
    for (const capabilityId of currentCapabilities) {
      if (existing.has(capabilityId)) continue;
      const instance = device.makeCapabilityInstance(capabilityId, (value) => {
        const previous = this.deviceStates.get(deviceId);
        if (!previous) return;
        const next = {
          ...previous,
          capabilities: {
            ...previous.capabilities,
            [capabilityId]: safeValue(value),
          },
        };
        if (equal(previous, next)) return;
        this.deviceEpoch.set(deviceId, ++this.mutationEpoch);
        this.deviceStates.set(deviceId, next);
        this.enqueue('device.upsert', next)
          .then(() => this.scheduleDrain(0))
          .catch((error) => this.reportFailure(error));
      });
      existing.set(capabilityId, instance);
    }
    this.capabilityInstances.set(deviceId, existing);

    if (!this.deviceListeners.has(deviceId) && typeof device.on === 'function') {
      const update = () => this.handleUpsert(device);
      const remove = (deleted) => this.handleRemoval(deleted || device);
      device.on('update', update);
      device.on('delete', remove);
      this.deviceListeners.set(deviceId, [[device, 'update', update], [device, 'delete', remove]]);
    }
  }

  async handleUpsert(device) {
    try {
      const next = normalizeDevice(device);
      const previous = this.deviceStates.get(next.id);
      this.deviceEpoch.set(next.id, ++this.mutationEpoch);
      this.deviceStates.set(next.id, next);
      this.watchDevice(device);
      if (!previous || !equal(previous, next)) {
        await this.enqueue('device.upsert', next);
        this.scheduleDrain(0);
      }
    } catch (error) {
      this.reportFailure(error);
    }
  }

  async handleRemoval(device) {
    const deviceId = device && device.id;
    if (typeof deviceId !== 'string' || !deviceId) return;
    this.deviceEpoch.set(deviceId, ++this.mutationEpoch);
    this.deviceStates.delete(deviceId);
    this.unwatchDevice(deviceId);
    try {
      await this.enqueue('device.remove', { id: deviceId });
      this.scheduleDrain(0);
    } catch (error) {
      this.reportFailure(error);
    }
  }

  unwatchDevice(deviceId) {
    for (const instance of this.capabilityInstances.get(deviceId)?.values() || []) {
      instance.destroy();
    }
    this.capabilityInstances.delete(deviceId);
    for (const [target, event, listener] of this.deviceListeners.get(deviceId) || []) {
      target.removeListener(event, listener);
    }
    this.deviceListeners.delete(deviceId);
  }

  async enqueue(type, data, pending = false) {
    return this.serialize(async () => {
      if (this.state.overflow) throw new Error('queue_overflow_latched');
      const event = {
        event_id: crypto.randomUUID(),
        source_id: this.state.source_id,
        sequence: this.state.next_sequence,
        homey_id: this.state.source_id,
        occurred_at: new Date().toISOString(),
        type,
        data,
        ...(pending ? { pending: true } : {}),
      };
      const next = {
        ...this.state,
        next_sequence: this.state.next_sequence + 1,
        events: [...this.state.events, event],
      };
      await this.persistState(next);
      return event;
    });
  }

  scheduleDrain(delay) {
    if (this.stopped || this.retryTimer) return;
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.drain().catch((error) => {
        this.reportFailure(error);
        this.retryCount += 1;
        const delayMs = Math.min(1000 * (2 ** Math.min(this.retryCount, 8)), 300000);
        this.scheduleDrain(delayMs);
      });
    }, delay);
  }

  async drain() {
    if (this.stopped) return;
    const first = this.state.events[0];
    if (!first) {
      if (this.state.overflow && this.state.overflow_reason !== 'snapshot_exceeds_capacity') {
        await this.enqueueOverflowGap();
        this.scheduleDrain(0);
      }
      return;
    }
    if (first.pending) return;
    const events = [];
    for (const event of this.state.events) {
      if (event.pending || events.length >= BATCH_SIZE) break;
      const { pending, ...wireEvent } = event;
      events.push(wireEvent);
    }
    const url = endpointSettings(this.settings);
    const token = this.settings.get('senderSecret');
    if (typeof token !== 'string' || token.length < 32) {
      throw new Error('sender_secret_not_configured');
    }
    const ca = certificateAuthority(this.settings);
    const acknowledged = await this.request({ url, token, ca, events });
    await this.serialize(async () => {
      const expected = events.map((event) => event.event_id);
      const actual = this.state.events.slice(0, expected.length).map((event) => event.event_id);
      if (!equal(actual, expected) || !equal(acknowledged, expected)) {
        throw new Error('outbox_ack_order_mismatch');
      }
      const next = {
        ...this.state,
        events: this.state.events.slice(expected.length),
        overflow: this.state.overflow && !events.some(
          (event) => event.type === 'gap' && event.data.reason === 'outbox_overflow',
        ),
        overflow_reason: events.some(
          (event) => event.type === 'gap' && event.data.reason === 'outbox_overflow',
        ) ? null : this.state.overflow_reason,
      };
      await this.persistState(next);
      this.retryCount = 0;
      const previous = this.settings.get(STATUS_KEY) || {};
      this.settings.set(STATUS_KEY, {
        ...previous,
        state: next.overflow
          ? 'queue_overflow'
          : (this.connected ? 'connected' : 'disconnected'),
        error: next.overflow ? next.overflow_reason : null,
        queued_events: next.events.length,
        queue_bytes: Buffer.byteLength(JSON.stringify(next)),
        overflow: next.overflow,
        gap_count: next.gap_count,
        last_acknowledged_at: new Date().toISOString(),
        last_event_at: previous.last_event_at,
      });
    });
    if (events.some(
      (event) => event.type === 'gap' && event.data.reason === 'outbox_overflow',
    )) {
      try {
        await this.reconcile('reconnect');
      } catch (error) {
        this.reportFailure(error);
        this.scheduleSnapshotRetry('reconnect');
      }
      this.scheduleDrain(0);
      return;
    }
    if (this.state.events.length && !this.state.events[0].pending) {
      this.scheduleDrain(0);
    }
  }

  async enqueueOverflowGap() {
    return this.serialize(async () => {
      if (!this.state.overflow || this.state.events.length) return;
      const event = {
        event_id: crypto.randomUUID(),
        source_id: this.state.source_id,
        sequence: this.state.next_sequence,
        homey_id: this.state.source_id,
        occurred_at: new Date().toISOString(),
        type: 'gap',
        data: { reason: this.state.overflow_reason || 'outbox_overflow' },
      };
      const next = {
        ...this.state,
        next_sequence: this.state.next_sequence + 1,
        events: [event],
      };
      await this.persistState(next);
    });
  }

  async stop() {
    this.stopped = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.snapshotRetryTimer) clearTimeout(this.snapshotRetryTimer);
    this.retryTimer = null;
    this.snapshotRetryTimer = null;
    await this.mutation;
    for (const [target, event, listener] of this.bound) {
      target.removeListener(event, listener);
    }
    for (const instances of this.capabilityInstances.values()) {
      for (const instance of instances.values()) instance.destroy();
    }
    for (const listeners of this.deviceListeners.values()) {
      for (const [target, event, listener] of listeners) {
        target.removeListener(event, listener);
      }
    }
    this.writeStatus('stopped');
  }
}

module.exports = {
  EventDrivenObserver,
  normalizeDevice,
  endpointSettings,
  certificateAuthority,
  postBatch,
  MAX_QUEUE_BYTES,
  MAX_QUEUE_EVENTS,
};
