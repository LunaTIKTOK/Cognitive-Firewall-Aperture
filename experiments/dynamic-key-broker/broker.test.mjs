// SPDX-License-Identifier: MIT
import test from 'node:test';
import { createBroker } from './broker.mjs';

function equal(actual, expected) {
  if (actual !== expected) throw new Error(`Expected ${expected}, got ${actual}`);
}

function rejects(fn, code) {
  try {
    fn();
  } catch (error) {
    equal(error.message, code);
    return;
  }
  throw new Error(`Expected ${code}`);
}

function fixture() {
  let time = 1000;
  const { admin, forPrincipal } = createBroker({ clock: () => time });
  admin.createResource('sample');
  admin.grant('sample', 'actor-a');
  const a = forPrincipal('actor-a');
  const b = forPrincipal('actor-b');
  const e = admin.seal('sample', Buffer.from('synthetic payload'));
  return { admin, a, b, e, advance: ms => { time += ms; } };
}

function flip(value) {
  const bytes = Buffer.from(value, 'base64url');
  bytes[0] ^= 1;
  return bytes.toString('base64url');
}

test('authorized round trip and canonical property ordering', () => {
  const { a, e } = fixture();
  const token = a.issue(e);
  equal(Buffer.from(token, 'base64url').length, 32);
  const reordered = Object.fromEntries(Object.entries(e).reverse());
  equal(a.redeem(token, reordered).toString(), 'synthetic payload');
});

test('empty plaintext and maximum plaintext round trip', () => {
  const { admin, a } = fixture();
  for (const length of [0, 65536]) {
    const data = Buffer.alloc(length, 7);
    const e = admin.seal('sample', data);
    equal(a.redeem(a.issue(e), e).equals(data), true);
  }
  rejects(() => admin.seal('sample', Buffer.alloc(65537)), 'INVALID_PLAINTEXT');
  rejects(() => admin.seal('sample', 'text'), 'INVALID_PLAINTEXT');
});

test('access interface excludes administration and key material', () => {
  const { a } = fixture();
  equal(Object.keys(a).sort().join(','), 'issue,redeem');
  equal(Object.isFrozen(a), true);
});

test('ungranted principal cannot issue', () => {
  const { b, e } = fixture();
  rejects(() => b.issue(e), 'ACCESS_DENIED');
});

test('replay fails', () => {
  const { a, e } = fixture();
  const token = a.issue(e);
  a.redeem(token, e);
  rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
});

test('exact expiration boundary fails', () => {
  const { a, e, advance } = fixture();
  const token = a.issue(e, 10);
  advance(10);
  rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
});

test('one millisecond before expiry succeeds', () => {
  const { a, e, advance } = fixture();
  const token = a.issue(e, 10);
  advance(9);
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('another authorized principal cannot use the permit', () => {
  const { admin, a, b, e } = fixture();
  admin.grant('sample', 'actor-b');
  const token = a.issue(e);
  rejects(() => b.redeem(token, e), 'INVALID_PERMIT');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('same-resource ciphertext swap fails without consuming matched permit', () => {
  const { admin, a, e } = fixture();
  const other = admin.seal('sample', Buffer.from('synthetic payload'));
  const token = a.issue(e);
  rejects(() => a.redeem(token, other), 'INVALID_PERMIT');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('cross-resource substitution fails', () => {
  const { admin, a, e } = fixture();
  admin.createResource('other');
  admin.grant('other', 'actor-a');
  const altered = { ...e, resource: 'other' };
  rejects(() => a.redeem(a.issue(e), altered), 'INVALID_PERMIT');
  rejects(() => a.redeem(a.issue(altered), altered), 'AUTHENTICATION_FAILED');
});

test('revocation blocks outstanding permits and subsequent issuance', () => {
  const { admin, a, e } = fixture();
  const token = a.issue(e);
  admin.revoke('sample', 'actor-a');
  rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
  rejects(() => a.issue(e), 'ACCESS_DENIED');
});

test('regrant never resurrects old permits', () => {
  const { admin, a, e } = fixture();
  const token = a.issue(e);
  admin.revoke('sample', 'actor-a');
  admin.grant('sample', 'actor-a');
  rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
});

test('rotation invalidates permits and preserves authorized historical reads', () => {
  const { admin, a, b, e } = fixture();
  const old = a.issue(e);
  equal(admin.rotate('sample'), 2);
  rejects(() => a.redeem(old, e), 'INVALID_PERMIT');
  const next = admin.seal('sample', Buffer.from('new synthetic payload'));
  equal(next.keyVersion, 2);
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
  equal(a.redeem(a.issue(next), next).toString(), 'new synthetic payload');
  rejects(() => b.issue(e), 'ACCESS_DENIED');
  rejects(() => b.issue(next), 'ACCESS_DENIED');
  const altered = { ...e, keyVersion: 2 };
  rejects(() => a.redeem(a.issue(altered), altered), 'AUTHENTICATION_FAILED');
});

for (const field of ['iv', 'ciphertext', 'tag']) {
  test(`GCM rejects altered ${field} and consumes the attempted permit`, () => {
    const { a, e } = fixture();
    const altered = { ...e, [field]: flip(e[field]) };
    const token = a.issue(altered);
    rejects(() => a.redeem(token, altered), 'AUTHENTICATION_FAILED');
    rejects(() => a.redeem(token, altered), 'INVALID_PERMIT');
  });
}

test('unsupported algorithms, versions and key references fail closed', () => {
  const { a, e } = fixture();
  rejects(() => a.issue({ ...e, algorithm: 'AES-128-GCM' }), 'UNSUPPORTED_ALGORITHM');
  rejects(() => a.issue({ ...e, version: 2 }), 'UNSUPPORTED_VERSION');
  rejects(() => a.issue({ ...e, keyVersion: '1' }), 'INVALID_KEY_VERSION');
  rejects(() => a.issue({ ...e, keyVersion: 2 }), 'UNKNOWN_KEY_VERSION');
  rejects(() => a.issue({ ...e, resource: 'missing' }), 'UNKNOWN_RESOURCE');
});

test('exact envelope shape rejects extra fields, missing fields and accessors', () => {
  const { a, e } = fixture();
  const { tag, ...missing } = e;
  const accessor = { ...e, get tag() { throw new Error('GETTER_INVOKED'); } };
  for (const bad of [null, [], missing, { ...e, extra: true }, accessor,
    { ...e, [Symbol('extra')]: 1 }]) {
    rejects(() => a.issue(bad), 'INVALID_ENVELOPE');
  }
});

test('encoding must be canonical, bounded and correctly sized', () => {
  const { a, e } = fixture();
  for (const ciphertext of ['AA==', 'AB', 'a+b/', 42, 'A'.repeat(87383)]) {
    rejects(() => a.issue({ ...e, ciphertext }), 'INVALID_ENCODING');
  }
  rejects(() => a.issue({ ...e, iv: 'AA' }), 'INVALID_LENGTH');
  rejects(() => a.issue({ ...e, tag: 'AA' }), 'INVALID_LENGTH');
});

test('invalid TTL and invalid tokens fail', () => {
  const { a, e } = fixture();
  for (const ttl of [0, -1, 1.5, 30001, Infinity, '10']) {
    rejects(() => a.issue(e, ttl), 'INVALID_TTL');
  }
  for (const token of [null, '', 'A'.repeat(43)]) {
    rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
  }
});

test('expired entries free bounded permit capacity', () => {
  const { a, e, advance } = fixture();
  for (let i = 0; i < 1024; i++) a.issue(e, 1);
  rejects(() => a.issue(e), 'PERMIT_LIMIT');
  advance(1);
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
});

test('key capacity fails without discarding historical keys', () => {
  const { admin, a, e } = fixture();
  for (let i = 1; i < 16; i++) admin.rotate('sample');
  rejects(() => admin.rotate('sample'), 'KEY_LIMIT');
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
});

test('clock rollback fails closed', () => {
  const { a, e, advance } = fixture();
  const token = a.issue(e);
  advance(-1);
  rejects(() => a.redeem(token, e), 'INVALID_CLOCK');
});

// Regression tests for bounded encryption and authorization lifecycle.
function limitedFixture(limit) {
  const { admin, forPrincipal } = createBroker({
    clock: () => 1000,
    maxEncryptionsPerKey: limit
  });
  admin.createResource('sample');
  admin.grant('sample', 'actor-a');
  return { admin, a: forPrincipal('actor-a') };
}

test('constructor rejects invalid and unbounded encryption limits', () => {
  for (const maxEncryptionsPerKey of [
    0, -1, 1.5, 2 ** 20 + 1, Number.MAX_SAFE_INTEGER,
    Number.MAX_SAFE_INTEGER + 1, Infinity, -Infinity, NaN,
    '2', null, false, true, 2n, {}, []
  ]) {
    rejects(() => createBroker({ maxEncryptionsPerKey }),
      'INVALID_ENCRYPTION_LIMIT');
  }
  for (const maxEncryptionsPerKey of [1, 2, 2 ** 20]) {
    const { admin } = createBroker({ maxEncryptionsPerKey });
    admin.createResource('sample');
    equal(admin.seal('sample', Buffer.alloc(0)).keyVersion, 1);
  }
});

test('exact encryption limit includes empty and maximum plaintext', () => {
  const { admin, a } = limitedFixture(2);
  const first = admin.seal('sample', Buffer.alloc(0));
  const second = admin.seal('sample', Buffer.alloc(65536, 7));
  const token = a.issue(first);
  for (let i = 0; i < 3; i++) {
    rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
  }
  equal(a.redeem(token, first).length, 0);
  equal(a.redeem(a.issue(second), second).equals(Buffer.alloc(65536, 7)), true);
  rejects(() => admin.seal('sample', Buffer.from('x')), 'ENCRYPTION_LIMIT');
});

test('explicit rotation renews budget and retains historical decrypt access', () => {
  const { admin, a } = limitedFixture(1);
  const old = admin.seal('sample', Buffer.from('old'));
  const token = a.issue(old);
  rejects(() => admin.seal('sample', Buffer.from('x')), 'ENCRYPTION_LIMIT');
  equal(admin.rotate('sample'), 2);
  rejects(() => a.redeem(token, old), 'INVALID_PERMIT');
  const next = admin.seal('sample', Buffer.from('new'));
  equal(next.keyVersion, 2);
  rejects(() => admin.seal('sample', Buffer.from('x')), 'ENCRYPTION_LIMIT');
  equal(a.redeem(a.issue(old), old).toString(), 'old');
  equal(a.redeem(a.issue(next), next).toString(), 'new');
});

test('encryption budgets are independent across resources', () => {
  const { admin } = limitedFixture(1);
  admin.createResource('other');
  admin.seal('sample', Buffer.alloc(0));
  rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
  equal(admin.seal('other', Buffer.alloc(0)).keyVersion, 1);
  admin.rotate('sample');
  rejects(() => admin.seal('other', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
  equal(admin.seal('sample', Buffer.alloc(0)).keyVersion, 2);
});

test('policy changes and decryption cannot replenish encryption budget', () => {
  const { admin, a } = limitedFixture(1);
  const e = admin.seal('sample', Buffer.from('data'));
  admin.revoke('sample', 'actor-a');
  admin.grant('sample', 'actor-a');
  equal(a.redeem(a.issue(e), e).toString(), 'data');
  const altered = { ...e, tag: flip(e.tag) };
  rejects(() => a.redeem(a.issue(altered), altered), 'AUTHENTICATION_FAILED');
  rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
});

test('invalid plaintext and unknown resources do not reserve a slot', () => {
  const { admin } = limitedFixture(1);
  rejects(() => admin.seal('sample', 'bad'), 'INVALID_PLAINTEXT');
  rejects(() => admin.seal('sample', Buffer.alloc(65537)), 'INVALID_PLAINTEXT');
  rejects(() => admin.seal('missing', Buffer.alloc(0)), 'UNKNOWN_RESOURCE');
  equal(admin.seal('sample', Buffer.alloc(0)).keyVersion, 1);
  rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
});

test('post-construction options changes cannot raise the encryption limit', () => {
  const options = { maxEncryptionsPerKey: 1 };
  const { admin } = createBroker(options);
  options.maxEncryptionsPerKey = Infinity;
  admin.createResource('sample');
  admin.seal('sample', Buffer.alloc(0));
  rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
});

test('exhausted final key and failed rotation preserve historical access', () => {
  const { admin, a } = limitedFixture(1);
  const history = [];
  for (let version = 1; version <= 16; version++) {
    if (version > 1) equal(admin.rotate('sample'), version);
    const e = admin.seal('sample', Buffer.from(String(version)));
    equal(e.keyVersion, version);
    history.push(e);
    rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
  }
  const token = a.issue(history[0]);
  rejects(() => admin.rotate('sample'), 'KEY_LIMIT');
  rejects(() => admin.seal('sample', Buffer.alloc(0)), 'ENCRYPTION_LIMIT');
  equal(a.redeem(token, history[0]).toString(), '1');
  for (const e of history) {
    equal(a.redeem(a.issue(e), e).toString(), String(e.keyVersion));
  }
});

test('effective policy changes invalidate every permit on that resource', () => {
  const { admin, a, b, e } = fixture();
  const beforeGrant = a.issue(e);
  admin.grant('sample', 'actor-b');
  rejects(() => a.redeem(beforeGrant, e), 'INVALID_PERMIT');
  const first = a.issue(e);
  const second = b.issue(e);
  admin.revoke('sample', 'actor-b');
  rejects(() => a.redeem(first, e), 'INVALID_PERMIT');
  rejects(() => b.redeem(second, e), 'INVALID_PERMIT');
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
});

test('no-op policy updates preserve outstanding permits', () => {
  const { admin, a, e } = fixture();
  const token = a.issue(e);
  admin.grant('sample', 'actor-a');
  admin.revoke('sample', 'actor-b');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('policy and rotation changes stay scoped to their resource', () => {
  const { admin, a, e } = fixture();
  admin.createResource('other');
  const token = a.issue(e);
  admin.grant('other', 'actor-a');
  admin.rotate('other');
  admin.revoke('other', 'actor-a');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('a newly granted principal can read historical ciphertext', () => {
  const { admin, b, e } = fixture();
  admin.rotate('sample');
  admin.grant('sample', 'actor-b');
  equal(b.redeem(b.issue(e), e).toString(), 'synthetic payload');
});

test('malformed redemption does not consume a valid matching permit', () => {
  const { a, e } = fixture();
  const token = a.issue(e);
  rejects(() => a.redeem(token, { ...e, tag: 'AA' }), 'INVALID_LENGTH');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('invalid clock readings reject issuance and redemption', () => {
  let time = 1000;
  const { admin, forPrincipal } = createBroker({ clock: () => time });
  admin.createResource('sample');
  admin.grant('sample', 'actor-a');
  const a = forPrincipal('actor-a');
  const e = admin.seal('sample', Buffer.alloc(0));
  const token = a.issue(e, 10);
  for (const invalid of [999, -1, NaN, Infinity, 1000.5, '1000',
    Number.MAX_SAFE_INTEGER - 29999]) {
    time = invalid;
    rejects(() => a.issue(e), 'INVALID_CLOCK');
    rejects(() => a.redeem(token, e), 'INVALID_CLOCK');
  }
  time = 1010;
  rejects(() => a.redeem(token, e), 'INVALID_PERMIT');
});

test('failed grant capacity update preserves current authorization', () => {
  const { admin, a, e } = fixture();
  for (let i = 1; i < 256; i++) admin.grant('sample', `p-${i}`);
  const token = a.issue(e);
  rejects(() => admin.grant('sample', 'overflow'), 'GRANT_LIMIT');
  equal(a.redeem(token, e).toString(), 'synthetic payload');
});

test('resource capacity rejects additional resources without losing existing data', () => {
  const { admin, a, e } = fixture();
  for (let i = 1; i < 64; i++) admin.createResource(`r-${i}`);
  rejects(() => admin.createResource('overflow'), 'RESOURCE_LIMIT');
  rejects(() => admin.createResource('sample'), 'RESOURCE_EXISTS');
  equal(a.redeem(a.issue(e), e).toString(), 'synthetic payload');
});
