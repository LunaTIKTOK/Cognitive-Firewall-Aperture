// SPDX-License-Identifier: MIT
import { randomBytes, createHash, createCipheriv, createDecipheriv } from 'node:crypto';

const VERSION = 1;
const ALGORITHM = 'AES-256-GCM';
const CIPHER = 'aes-256-gcm';
const MAX_BYTES = 65536;
const MAX_RESOURCES = 64;
const MAX_KEYS = 16;
const MAX_GRANTS = 256;
const MAX_PERMITS = 1024;
const MAX_TTL = 30000;
const MAX_ENCRYPTIONS_PER_KEY = 2 ** 20;
const FIELDS = [
  'version', 'algorithm', 'resource', 'keyVersion', 'iv', 'ciphertext', 'tag'
];

function check(condition, code) {
  if (!condition) throw new Error(code);
}

function identifier(value) {
  check(typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value),
    'INVALID_IDENTIFIER');
  return value;
}

function encode(bytes) {
  return bytes.toString('base64url');
}

function decode(value, max, exact = false) {
  check(typeof value === 'string' && value.length <= Math.ceil(max * 4 / 3)
    && /^[A-Za-z0-9_-]*$/.test(value), 'INVALID_ENCODING');
  const bytes = Buffer.from(value, 'base64url');
  check(encode(bytes) === value, 'INVALID_ENCODING');
  check(exact ? bytes.length === max : bytes.length <= max, 'INVALID_LENGTH');
  return bytes;
}

function metadata(e) {
  return [e.version, e.algorithm, e.resource, e.keyVersion];
}

function aad(e) {
  return Buffer.from(JSON.stringify(metadata(e)), 'utf8');
}

function digest(e) {
  const canonical = [...metadata(e), e.iv, e.ciphertext, e.tag];
  return createHash('sha256').update(JSON.stringify(canonical), 'utf8').digest('hex');
}

function parseEnvelope(input) {
  check(input !== null && typeof input === 'object' && !Array.isArray(input),
    'INVALID_ENVELOPE');
  const proto = Object.getPrototypeOf(input);
  check(proto === Object.prototype || proto === null, 'INVALID_ENVELOPE');
  const descriptors = Object.getOwnPropertyDescriptors(input);
  check(Reflect.ownKeys(descriptors).length === FIELDS.length, 'INVALID_ENVELOPE');
  const e = Object.create(null);
  for (const field of FIELDS) {
    check(Object.hasOwn(descriptors, field), 'INVALID_ENVELOPE');
    const d = descriptors[field];
    check(d && Object.hasOwn(d, 'value') && d.enumerable, 'INVALID_ENVELOPE');
    e[field] = d.value;
  }
  check(e.version === VERSION, 'UNSUPPORTED_VERSION');
  check(e.algorithm === ALGORITHM, 'UNSUPPORTED_ALGORITHM');
  identifier(e.resource);
  check(Number.isSafeInteger(e.keyVersion) && e.keyVersion >= 1
    && e.keyVersion <= MAX_KEYS, 'INVALID_KEY_VERSION');
  const iv = decode(e.iv, 12, true);
  const tag = decode(e.tag, 16, true);
  const ciphertext = decode(e.ciphertext, MAX_BYTES);
  return { e, iv, tag, ciphertext, digest: digest(e) };
}

function decrypt(key, parsed) {
  try {
    const decipher = createDecipheriv(CIPHER, key, parsed.iv, { authTagLength: 16 });
    decipher.setAAD(aad(parsed.e));
    decipher.setAuthTag(parsed.tag);
    const pending = decipher.update(parsed.ciphertext);
    const final = decipher.final();
    return Buffer.concat([pending, final]);
  } catch {
    throw new Error('AUTHENTICATION_FAILED');
  }
}

function newKey() {
  return { material: randomBytes(32), encryptions: 0 };
}

// Trusted application configuration only. The hard ceiling cannot be raised.
export function createBroker({
  clock = Date.now,
  maxEncryptionsPerKey = MAX_ENCRYPTIONS_PER_KEY
} = {}) {
  check(typeof clock === 'function', 'INVALID_CLOCK');
  check(Number.isSafeInteger(maxEncryptionsPerKey)
    && maxEncryptionsPerKey >= 1
    && maxEncryptionsPerKey <= MAX_ENCRYPTIONS_PER_KEY,
  'INVALID_ENCRYPTION_LIMIT');
  const resources = new Map();
  const permits = new Map();
  let lastTime = 0;

  function now() {
    const value = clock();
    check(Number.isSafeInteger(value) && value >= lastTime
      && value <= Number.MAX_SAFE_INTEGER - MAX_TTL, 'INVALID_CLOCK');
    lastTime = value;
    for (const [token, permit] of permits) {
      if (permit.expires <= value) permits.delete(token);
    }
    return value;
  }

  function resource(id) {
    const r = resources.get(identifier(id));
    check(r, 'UNKNOWN_RESOURCE');
    return r;
  }

  function invalidate(id) {
    for (const [token, permit] of permits) {
      if (permit.resource === id) permits.delete(token);
    }
  }

  function createResource(id) {
    identifier(id);
    check(!resources.has(id), 'RESOURCE_EXISTS');
    check(resources.size < MAX_RESOURCES, 'RESOURCE_LIMIT');
    resources.set(id, {
      keys: new Map([[1, newKey()]]),
      keyEpoch: 1,
      policyEpoch: 0n,
      grants: new Set()
    });
  }

  function setGrant(id, principal, allowed) {
    const r = resource(id);
    identifier(principal);
    if (r.grants.has(principal) === allowed) return;
    if (allowed) {
      check(r.grants.size < MAX_GRANTS, 'GRANT_LIMIT');
      r.grants.add(principal);
    } else {
      r.grants.delete(principal);
    }
    r.policyEpoch++;
    invalidate(id);
  }

  function rotate(id) {
    const r = resource(id);
    check(r.keys.size < MAX_KEYS, 'KEY_LIMIT');
    const next = r.keyEpoch + 1;
    r.keys.set(next, newKey());
    r.keyEpoch = next;
    invalidate(id);
    return next;
  }

  function seal(id, plaintext) {
    check(Buffer.isBuffer(plaintext) && plaintext.length <= MAX_BYTES,
      'INVALID_PLAINTEXT');
    const bytes = Buffer.from(plaintext);
    check(bytes.length <= MAX_BYTES, 'INVALID_PLAINTEXT');
    const r = resource(id);
    const e = {
      version: VERSION,
      algorithm: ALGORITHM,
      resource: id,
      keyVersion: r.keyEpoch
    };
    const key = r.keys.get(e.keyVersion);
    check(key, 'UNKNOWN_KEY_VERSION');
    check(key.encryptions < maxEncryptionsPerKey, 'ENCRYPTION_LIMIT');
    // Reserve before generating an IV or invoking GCM. Never refund a slot.
    key.encryptions++;
    const iv = randomBytes(12);
    const cipher = createCipheriv(CIPHER, key.material, iv,
      { authTagLength: 16 });
    cipher.setAAD(aad(e));
    const ciphertext = Buffer.concat([cipher.update(bytes), cipher.final()]);
    return Object.freeze({ ...e, iv: encode(iv), ciphertext: encode(ciphertext),
      tag: encode(cipher.getAuthTag()) });
  }

  // Only a trusted authentication adapter may obtain a principal-bound interface.
  function forPrincipal(principal) {
    identifier(principal);

    function issue(envelope, ttlMs = 5000) {
      check(Number.isSafeInteger(ttlMs) && ttlMs >= 1 && ttlMs <= MAX_TTL,
        'INVALID_TTL');
      const parsed = parseEnvelope(envelope);
      const time = now();
      const id = parsed.e.resource;
      const r = resource(id);
      check(r.grants.has(principal), 'ACCESS_DENIED');
      check(r.keys.has(parsed.e.keyVersion), 'UNKNOWN_KEY_VERSION');
      check(permits.size < MAX_PERMITS, 'PERMIT_LIMIT');
      let token;
      do {
        token = encode(randomBytes(32));
      } while (permits.has(token));
      permits.set(token, {
        principal, resource: id, operation: 'decrypt', digest: parsed.digest,
        expires: time + ttlMs, policyEpoch: r.policyEpoch, keyEpoch: r.keyEpoch
      });
      return token;
    }

    function redeem(token, envelope) {
      check(typeof token === 'string' && /^[A-Za-z0-9_-]{43}$/.test(token),
        'INVALID_PERMIT');
      const parsed = parseEnvelope(envelope);
      const time = now();
      const p = permits.get(token);
      check(p && p.operation === 'decrypt' && p.principal === principal
        && p.resource === parsed.e.resource && p.digest === parsed.digest
        && time < p.expires, 'INVALID_PERMIT');
      const r = resources.get(p.resource);
      check(r && r.grants.has(principal) && r.policyEpoch === p.policyEpoch
        && r.keyEpoch === p.keyEpoch, 'ACCESS_DENIED');
      permits.delete(token);
      const key = r.keys.get(parsed.e.keyVersion);
      check(key, 'UNKNOWN_KEY_VERSION');
      return decrypt(key.material, parsed);
    }

    return Object.freeze({ issue, redeem });
  }

  const admin = Object.freeze({
    createResource,
    grant: (id, principal) => setGrant(id, principal, true),
    revoke: (id, principal) => setGrant(id, principal, false),
    seal,
    rotate
  });
  return Object.freeze({ admin, forPrincipal });
}
