# API v1 E2EE relay architecture and legacy endpoint deprecation

## Invariant

Distributed relay traffic is relay-blind E2EE: relay-owned state and logs contain only ciphertext plus safe routing metadata.

## Active API v1 routes

- `POST /api/v1/relay/servers/register`
- `POST /api/v1/relay/servers/unregister`
- `POST /api/v1/relay/servers/poll`
- `GET /api/v1/relay/servers/next` (existing callers)
- `POST /api/v1/relay/servers/next` (body-based reservation)
- `POST /api/v1/relay/requests`
- `POST /api/v1/relay/responses`
- `POST /api/v1/relay/responses/retrieve`

## Body-based reservation

For new integrations, POST JSON with `client_public_key`, `request_id`, and
`cancel_token`, plus optional `model` and `context_tier`. Do not put cancellation
proofs in URLs. Encrypt to the selected public key and submit the same request
identity and cancellation proof with the returned reservation token, deadline,
resolved model, and requested tier. Keep these credentials out of logs and
persisted telemetry. POST uses the same scheduler and admission checks as GET.

## Deprecated legacy routes

The following endpoints are deprecated and disabled by default, returning HTTP 410 unless
`TOKENPLACE_ENABLE_LEGACY_RELAY_ROUTES=1` is explicitly set for compatibility testing:

- `/sink`
- `/faucet`
- `/source`
- `/retrieve`
- `/next_server`

## Local workflow

1. Start relay.
2. Start desktop bridge compute node and confirm register + poll heartbeat.
3. Open landing-page chat and send a prompt.
4. Verify relay request/response path uses API v1 routes above and ciphertext envelopes.

## Common failure signatures

- Local provider selected when desktop bridge expected.
- Heartbeat-only compute node with no completed responses.
- Legacy endpoint usage returns `legacy_relay_endpoint_deprecated`.
- Any `stub` response indicates a regression.
- Any `E2EE_SENTINEL_*` plaintext in relay logs/state indicates E2EE regression.
