# Post-quantum application encryption for token.place

Status: proposed, documentation only. Tracked by K-450. This does not authorize
a protocol rollout or change the currently supported API v1 behavior.

## Problem and present contract

The relay carries encrypted application envelopes between a client and a compute
node. The node decrypts the prompt to run inference; this is not end-to-end
protection against the selected compute node.

In [the shared encryption code](../../encrypt.py), fresh AES-256 keys protect
payloads and RSA-2048 protects those keys. The default legacy payload mode is CBC,
which does not authenticate the ciphertext. The module also supports GCM; that
does not imply that every caller uses it. The [landing page UI](../../static/chat.js)
uses CBC for the v1 encrypted chat path. Although the shared helper defaults
to RSA-OAEP with SHA-256, the active v1 paths use PKCS#1 v1.5 padding for
browser compatibility. The [compute provider](../../api/v1/compute_provider.py)
calls [CryptoManager](../../utils/crypto/crypto_manager.py) to wrap the request
key; the [v1 response wrapper](../../api/v1/encryption.py) wraps the reply key.
Both explicitly select PKCS#1 v1.5. The RSA-wrapped AES key and the AES payload
are in the same application envelope, not separate exchanges.

```mermaid
sequenceDiagram
    participant C as Client
    participant R as Relay
    participant N as Compute node
    C->>R: Request compute selection
    R-->>C: Selected node RSA public key
    C->>R: Wrapped request key and encrypted payload
    R->>N: Forward application envelope
    N->>N: Decrypt and run inference
    N->>R: Wrapped reply key and encrypted result
    R-->>C: Forward reply envelope
    C->>C: Decrypt and correlate result
```

## Risk assessment

| Scenario | What breaks | What does not follow |
| --- | --- | --- |
| Someone records application envelopes and can later derive historical RSA private keys | They could unwrap the corresponding AES keys and decrypt captured prompts or replies. Each direction has a different recipient key. | AES-256 need not be broken. Breaking application RSA alone does not decrypt a recorded TLS session negotiated with independent ECDHE. |
| Someone steals a single existing private key | They can decrypt captured envelopes addressed to that key. Rotation limits this single-key exposure. | Frequent rotation does not protect envelopes if each matching historical private key can later be derived from its public key. |
| A relay controls discovery or the delivered client code | The client can be shown a different recipient key or run modified verification logic. Reusing a key within one conversation limits dissemination, not the trust placed in initial selection or replacement. | Switching to a post-quantum KEM alone does not authenticate who owns the selected key or make relay-served JavaScript trustworthy. |
| The selected compute node or client is compromised | Payload plaintext may be available at that endpoint. | Neither hybrid encryption nor bounded key lifetime prevents an endpoint from retaining plaintext. |

There is no verified practical break of arbitrary RSA-2048 in the rumor that
prompted this design. Treat it as unconfirmed, not as an incident or a release
emergency. The design addresses an independent long-term capture risk based on
what an adequately capable future quantum computer could do to RSA, and the
current lack of authenticated encryption in legacy CBC. See [NIST’s migration
context](https://csrc.nist.gov/pubs/ir/8547/final). There is no established
oracle, observed compromise, or measured retention in this source review.

The outer HTTPS connection is a separate layer. An RSA-only break does not
recover the keys of previously recorded sessions negotiated with ECDHE
(including sessions with an RSA certificate). A future quantum computer that
can also break classical (EC)DHE could expose the inner envelopes from recorded
handshakes and traffic. Whether a given capture stays protected depends on the
negotiated key exchange; this is not an audit of deployed TLS. See
[TLS 1.3](https://www.rfc-editor.org/rfc/rfc8446.html#section-1.2) and the NIST
migration report above.

```mermaid
flowchart LR
    A[Recorded application envelope] --> B[Wrapped AES key and payload]
    C[Matching historical RSA private key becomes recoverable] --> D[Historical request or reply can be decrypted]
    B --> D
    E[Recorded TLS handshake and traffic] --> F{Does the negotiated key exchange hold?}
    F -->|Yes| G[Inner envelope stays encrypted by TLS]
    F -->|No| B
```

## Recommendation

Use a versioned **hybrid HPKE** profile in a future API v2 revision, preferring
ML-KEM-768 with X25519 and AES-256-GCM via maintained, reviewed implementations.
[FIPS 203](https://csrc.nist.gov/pubs/fips/203/final) standardizes ML-KEM.
The [IETF HPKE PQ profile](https://datatracker.ietf.org/doc/draft-ietf-hpke-pq/)
is still a draft at design time. Pin its exact revision in an isolated
interoperability spike, not a production wire commitment. Confirm final or
reviewer-approved stable encoding, KDF, suite identifiers and test vectors
before freeze. Do not invent a combiner or mix TLS group encodings into HPKE.
If complete compatible libraries are unavailable, hold that profile rather
than implement custom primitives or silently use the legacy suite.

Bind the protocol version, selected profile, recipient key and request
correlation to the authenticated transcript. Require request-bound response
authentication and direction-separated keys from a reviewed protocol/library
construction; independently encrypting a reply to a public client key by itself
does not prove that the reply is from the recipient of the request. Reject
replays, incorrect context, unknown suites and malformed input without falling
back. The implementation design must specify safe lifetime, nonce handling,
and ordering before enabling streaming. Static recipient HPKE is not full
forward secrecy: compromise of a matching recipient private key still exposes
captured envelopes. Evaluate short-lived compute encryption keys with verifiable
expiry and disposal, and prove the claimed protection separately.

Keep zero-account client access and self-hosting. In ordinary anonymous mode,
relay-mediated key selection remains a trust decision. An independently verified
mode, if separately adopted, requires trusted client distribution and a
recipient key or delegation trusted independently of the relay, as discussed in
the [compute identity proposal](verified-compute-trust.md). Do not implement that
older proposal or make account authentication mandatory in this migration.
An intentionally selected relay that also runs inference is a compute endpoint;
silently replacing a selected node key is different. Keep conversation caching
and failover separate, after API v2; a client must be able to reconstruct state
on a newly chosen node without silent transcript migration.

```mermaid
sequenceDiagram
    participant C as Trusted client
    participant R as Forwarding relay
    participant N as Chosen compute node
    C->>R: Discover advertised profile and recipient key
    R-->>C: Candidate profile, key and optional trust evidence
    C->>C: Apply explicit trust and profile policy
    C->>R: Versioned authenticated hybrid envelope
    R->>N: Forward envelope without inference plaintext
    N->>N: Check context and freshness, then run inference
    N->>R: Request-bound authenticated reply
    R-->>C: Forward authenticated reply
    C->>C: Reject mismatches before releasing result
```

## Alternatives considered

| Alternative | Possible implementation | Why not lead with it |
| --- | --- | --- |
| Classical-only X25519 with AEAD | Introduce an authenticated, ephemeral classical protocol profile and retire CBC first. | Improves integrity and can improve forward secrecy, but does not address future quantum recovery of classical keys. |
| ML-KEM only | Use a maintained ML-KEM-768 HPKE profile and the same AEAD and versioning tests. | Simpler envelope, but loses the classical hedge against a PQ implementation or algorithm failure. |
| PQ hybrid TLS only | Enable an interoperable hybrid TLS group on client-to-relay and relay-to-node connections. | Valuable transport protection; does not protect the application envelope from a terminating relay. |
| Different hybrid HPKE profile | Evaluate ML-KEM with P-256 and a supported AEAD against the same browser, Python and desktop vectors. | Viable fallback design if independently reviewed; supporting two suites at launch broadens interoperability and downgrade complexity. |
| End-to-end hybrid TLS tunneled through relay | Forward opaque ordered sessions and move peer authentication and key updates into a mature secure-channel implementation. | Attractive where transports and clients permit it, but changes the relay's request/polling model and requires a browser-compatible transport and peer trust model. |

## Interoperability gate

[PyCryptodome HPKE](https://www.pycryptodome.org/src/protocol/hpke) and
[hpke-js](https://github.com/dajiaji/hpke-js) are candidates for the spike, not
selected production dependencies. Their documented support for the hybrid KEM
does not prove a shared HPKE profile: verify suite identifiers, public-key
serialization, key schedule and any exporter requirements against the chosen
draft revision. For example, the Python documentation lists HKDF-SHA256,
while a draft JOSE profile uses SHAKE256 with the same KEM. The KEM name alone
is not a wire contract. Browser support must be validated on the supported
browser and desktop matrix, not inferred from a Node-only pass.

## Implementation, validation and rollout

1. Before API v2 wire freeze, inventory the actual Python, browser, desktop and
   DSPACE call paths. Demonstrate complete profile parity with published vectors
   in at least two independent implementations. Measure envelope overhead and
   cold and warm latency on representative clients and compute.
2. Implement only the approved profile behind explicit opt-in. Require tests for
   malformed envelopes, replay, context and direction mismatch, independently
   verified versus relay-selected keys, key expiry and unsupported-client
   failure. Test both directions across all maintained clients. Use synthetic
   fixtures; keep raw prompts, ciphertext and keys out of telemetry.
3. Obtain independent cryptographic review of the transcript, reply binding,
   nonce/key lifecycle, downgrade policy, client distribution and implementation
   supply chain. Do not claim endpoint privacy or forward secrecy without evidence.
4. Roll out in staging, then explicit opt-in interoperability cohorts. Track safe
   failure categories and performance. Keep v1 legacy compatibility separately
   selectable during migration, never as a silent retry of a negotiated hybrid
   request. Retire the legacy suite only after adoption and an approved plan.
