# Dynamic Key Broker

Petit Lapin Cognitive Firewall | Synthetic in-memory prototype | MIT

Demonstrates short-lived, single-use decrypt permits, resource-level revocation, bounded encryption and key rotation using Node.js built-in cryptography.

## Quickstart

Save `broker.mjs` and `broker.test.mjs` in the same directory. Use Node.js 22 or newer. No package installation is required.

Run the tests locally

```sh
node --test broker.test.mjs
```

## Example

```js
import { createBroker } from './broker.mjs';

const { admin, forPrincipal } = createBroker();
admin.createResource('sample');
admin.grant('sample', 'actor-a');

// Synthetic stand-in for a trusted authentication adapter.
const access = forPrincipal('actor-a');
const envelope = admin.seal('sample', Buffer.from('synthetic payload'));
const permit = access.issue(envelope, 1000);
const plaintext = access.redeem(permit, envelope);

admin.rotate('sample');
admin.revoke('sample', 'actor-a');
```

Use synthetic data exclusively. Never supply actual secrets or personal data.

## Trust boundary

The trusted application owns `admin`, `forPrincipal` and the constructor configuration. An authentication adapter must independently verify caller identity before selecting a principal. A principal string alone proves nothing.

Give each caller only its bound access interface. Anyone holding that interface can exercise its authority. Interfaces bound to the same principal share that principal's authority. A permit also requires access to an interface bound to the matching principal.

Keep the constructor options, administration interface and principal selection function outside caller control. The injected clock must be trustworthy, synchronous and non-reentrant.

The prototype provides no authentication mechanism, HTTP API, network listener or SPIFFE integration. All operations are synchronous within one trusted process.

JavaScript closures and frozen objects reduce accidental API exposure. They provide no security isolation against hostile code executing in the same runtime. Inputs should be ordinary data objects produced by a trusted adapter. Hostile proxies, modified built-ins and runtime compromise are outside scope.

## Cryptographic design

- Each resource starts with an independently generated 32-byte encryption key. Every rotation generates another independent key. Keys remain inside the broker closure and have no export API.
- Each seal uses AES-256-GCM with a newly sampled random 96-bit IV and a 128-bit authentication tag. Random sampling does not guarantee IV uniqueness.
- AAD is the UTF-8 JSON encoding of `[version, algorithm, resource, keyVersion]`.
- The permit binds the SHA-256 digest of the UTF-8 JSON encoding of `[version, algorithm, resource, keyVersion, iv, ciphertext, tag]`. Binary fields use canonical unpadded base64url.
- The only accepted format is version 1 with algorithm `AES-256-GCM`. Envelope properties must be exactly the specified enumerable own data fields. Identifier syntax is restricted to 1-64 ASCII letters, digits, underscores or hyphens.
- A permit is an opaque random 32-byte token. Broker-side state binds it to a principal, decrypt operation, resource, envelope digest, expiration, policy epoch and key epoch.
- Issuance checks authorization, envelope structure and key availability. It does not establish ciphertext authenticity. GCM authentication occurs during redemption.
- A correctly matched permit is consumed before decryption, including when authentication fails. No plaintext is returned until authentication succeeds.
- A mismatched redemption fails without consuming a matching unexpired permit. Expiration is exclusive. Redemption at the deadline fails.

## Per-key encryption budget

Each key has an independent encryption counter. The default and absolute maximum are 1,048,576 attempts (2^20) per key. The trusted application may lower this ceiling when constructing a broker.

```js
const { admin } = createBroker({ maxEncryptionsPerKey: 2 });
admin.createResource('example');
admin.seal('example', Buffer.from('first'));
admin.seal('example', Buffer.from('second'));

// Another seal would throw ENCRYPTION_LIMIT.
admin.rotate('example');
admin.seal('example', Buffer.from('third'));
```

The option accepts safe integers from 1 through 1,048,576 inclusive. Omitting it or supplying `undefined` selects the bounded default. Invalid values throw `INVALID_ENCRYPTION_LIMIT`. No configuration value disables the limit or raises the hard ceiling.

After validating the plaintext and resource, the broker reserves a slot before generating an IV or invoking encryption. A subsequent cryptographic failure does not refund that slot. Empty plaintext consumes a slot. Invalid plaintext and unknown resources do not consume slots.

Exhaustion throws `ENCRYPTION_LIMIT` before further encryption. Existing permits and historical decryption remain available subject to normal authorization. Explicit rotation creates a new key with its own budget. Grant changes, permit issuance and decryption cannot replenish a key's budget.

The cap bounds exposure to random IV collisions. It cannot guarantee uniqueness, compensate for faulty randomness or establish a complete cryptographic usage policy. The broker does not track previously generated IVs or impose a lifetime limit on authentication attempts.

## Revocation and rotation

Each effective grant or revoke changes the resource policy epoch and removes all outstanding permits for that resource, including permits held by other principals. Repeating an existing grant or revoking an absent grant leaves the epoch unchanged. Regranting access cannot restore an earlier permit. Redemption checks current authorization and both epochs.

Rotation installs a fresh encryption key, increments the key epoch and invalidates outstanding permits for that resource. New seals use the latest version. Historical ciphertext remains readable with fresh permits under current authorization. Newly granted principals can therefore read historical ciphertext for that resource.

Revocation cannot withdraw plaintext already obtained. It prevents subsequent broker-mediated decryption while access remains revoked. Rotation does not re-encrypt earlier ciphertext or repair a compromised historical key.

## Bounds

| Item | Limit |
|---|---:|
| Resources | 64 |
| Retained key versions per resource | 16 |
| Encryption attempts per key by default | 1,048,576 |
| Maximum configurable encryption attempts per key | 1,048,576 |
| Minimum configurable encryption attempts per key | 1 |
| Granted principals per resource | 256 |
| Outstanding permits globally | 1,024 |
| Plaintext or ciphertext | 65,536 bytes |
| Permit TTL | 1-30,000 ms |
| Default TTL | 5,000 ms |

Expired permits are purged when issuance or redemption reaches the clock check. Capacity exhaustion rejects the affected operation. The broker refuses further rotation at the key limit and retains historical keys. If the final retained key exhausts its encryption budget, that resource cannot be sealed again within this broker instance.

The default clock uses `Date.now`. Invalid readings and observed backward movement reject clock-dependent operations. A later acceptable reading can resume operation. Administrative actions and sealing do not consult the permit clock.

Wall-clock rollback detection cannot guarantee elapsed real time. A stalled clock or an unobserved adjustment can extend effective permit lifetime. Use a trustworthy advancing clock appropriate to the deployment. Tests inject a deterministic millisecond clock.

## Threat model and limitations

The design addresses unauthorized broker requests, permit replay, ciphertext substitution, authenticated-encryption tampering and stale authorization within one trusted process.

It assumes trusted administration, correct authentication and principal binding, a trustworthy clock, secure runtime randomness and an uncompromised process.

Important residual risks include the following.

- An authorized caller can occupy the global permit pool and temporarily prevent other callers from obtaining permits. There are no per-principal quotas or rate limits.
- Distinct errors such as `UNKNOWN_RESOURCE` and `ACCESS_DENIED` can disclose resource existence. A service adapter should normalize external errors if that information is sensitive.
- Envelope field limits constrain accepted data. A trusted adapter must also bound incoming message sizes and object complexity before parsing or passing data to the broker.
- A caller with a valid grant can request fresh permits for structurally valid modified ciphertext. Authentication failures consume matching permits, but repeated attempts are not independently rate-limited.
- The encryption budget is local to each in-memory key. Any future persistence, cloning, backup restoration or multi-process design must preserve coordinated usage accounting and prevent counter rollback.
- All state disappears at process exit. Previously sealed data becomes unreadable when its keys are lost.
- There is no persistence, distributed coordination, durable audit trail, secure erasure guarantee, historical key retirement workflow or real compromise recovery.

Production use requires an authentication adapter, protected key infrastructure, durable policy and usage accounting, coordinated revocation, lifecycle controls, abuse prevention, monitoring and independent security review. No production security guarantee is made.

## References

- [NIST CSWP 39 - Considerations for Achieving Crypto Agility](https://doi.org/10.6028/NIST.CSWP.39) provides background on cryptographic agility. Algorithm migration is outside this prototype's scope.
- [SPIFFE concepts](https://spiffe.io/docs/latest/spiffe-about/spiffe-concepts/) describe workload identity concepts relevant to a future trusted authentication adapter. No SPIFFE credentials are handled here.

## License

MIT License

Copyright (c) 2026 Dynamic Key Broker contributors

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
