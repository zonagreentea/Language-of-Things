# Connection Codec with Consent Input

## Intent

Define a shared connection codec for Language of Things (LoT) that accepts an explicit consent input and gates connection lifecycle and hardware-affecting operations. Consent is policy metadata for the connection boundary; it does not change the existing two-bit tick representation.

## Goals

- Require consent to identify the user, connection, granted/denied state, permitted scopes, and expiry.
- Model request, presentation, authorization, validation, connection, execution, revocation, and disconnection.
- Validate consent and operation scope for each operation, and fail closed on missing, denied, expired, revoked, or mismatched consent.
- Keep user consent, connection policy, and device authorization distinct.
- Route gateway connect, action, stream-action, and failover paths through the codec.
- Emit structured audit events without credentials or unnecessary personal data.

## Non-goals

- Implement concrete Python, Swift, or Go libraries; this repository currently contains .l architecture descriptions.
- Change the two-bit tick semantics or add consent bits to the stream.
- Treat API authentication, device ownership, LOCKED state, or force=true as consent.

## Approaches

1. Define connection_codec.l as the shared contract and wire gateway operations through it. This is the recommended approach because it gives every adapter one policy boundary.
2. Embed the rules only in api_gateway.l. This is smaller but leaves the connection contract coupled to one adapter and unavailable to other runtimes.

## Proposed design

Add a CONNECTION_CODEC system with ConsentInput, lifecycle state, scope/expiry validation, operation authorization, revocation, device-authorization check, fail-closed dispatch, and compatible audit event fields. Update the gateway so all connect and effectful paths call the codec before side effects; remove none authorization and the consent-bypass meaning of force=true. Read-only status queries remain separate from hardware-affecting operations.

## Constraints and open implementation choices

- Preserve R(t) and the existing logical tick semantics.
- Represent expiry and event timestamps in an explicit UTC-compatible form.
- Keep operation scope names stable and explicit.
- Device authorization remains an independent check; user consent cannot stand in for it.
- Approval requested for this short design before implementation.
