# Ribbons

**Status: terminology accepted; bounded migration planned immediately after
M20D and before M20.5.**

A **Ribbon** is an external, credential-bearing capability adapter connected to
Magic Glass Box through a bounded, versioned contract. A Ribbon implements one
or more core-owned semantic surfaces while keeping provider credentials,
provider-native tooling, network access, and implementation details outside
workers and outside the MGB core.

Ribbon replaces **sidecar** as MGB's architectural term. The name describes the
relationship to the box rather than one deployment topology: a Ribbon may be a
local process, a container, a remote appliance, or an operator-managed hosted
service. It remains external and must cross the same typed authority boundary
whenever it leaves and re-enters the box.

## Vocabulary

| Term | Meaning |
| --- | --- |
| Capability surface | A core-owned semantic operation such as `work.get`, `checks.read`, `inference.invoke`, or `execution.submit` |
| Provider | An implementation of one or more capability versions, such as GitHub, Jira, an inference service, or a controlled runner |
| Controller | One configured provider instance with pinned deployment, resource, account, and credential scope |
| Project binding | An explicit route from one capability version to one authorized controller |
| Ribbon | The external adapter boundary through which MGB reaches that controller without exposing its native client or credentials |
| Runtime adapter | The contract that launches an agent process; it is not a Ribbon merely because the launched worker is an agent |

Agents address capability surfaces, never Ribbons or provider transports. A
project with no authorized binding for a surface has no such capability. MGB
does not discover a default Ribbon, fall back to a provider CLI, or hand an
agent a raw endpoint.

```text
networkless agent
       |
       | bounded semantic operation
       v
Magic Glass Box -- policy, authority, ledger, limits --> project binding
                                                            |
                                                            v
                                                     pinned Ribbon
                                                            |
                                                            v
                                                 external controller/API
```

## Boundary rules

- The core owns capability names, schemas, versions, authorization points,
  lifecycle meaning, idempotency, budgets, and durable operation identity.
- A Ribbon owns provider credentials, provider-specific configuration,
  upstream networking, protocol translation, and bounded reconciliation of
  uncertain provider effects.
- Workers receive neither reusable credentials nor the Ribbon endpoint, native
  provider client, arbitrary destination, or raw command surface.
- Inputs and outputs are typed, bounded, provider-neutral data. Authentication
  proves which Ribbon supplied bytes; it does not make provider content trusted
  instructions.
- A Ribbon may advertise only declared versions. Advertising an operation does
  not make it agent-facing or grant a project binding.
- Revocation is a hard stop. An uncertain external effect may remain unresolved
  rather than silently reacquiring authority through another Ribbon.
- Service, inference, controlled-execution, and interaction contracts remain
  distinct authority classes even when they reuse Ribbon framing, health,
  registration, or transport primitives. Ribbon is not a generic remote-call
  plugin API.

## Migration rule

The implemented `service-sidecar` CLI, schema IDs, database names, event kinds,
and documentation are existing machine and historical contracts. They remain
truthful until the post-M20D migration; this decision does not rename them in
place or reinterpret stored authority.

The migration is one bounded compatibility change, not a rolling vocabulary
drift:

1. inventory every human-facing and machine-facing use of `sidecar`, separating
   historical/versioned identifiers from current product vocabulary;
2. make Ribbon the public domain, CLI, help, configuration, and documentation
   term in one reviewed slice;
3. either preserve a legacy machine identifier behind one outer compatibility
   adapter or introduce a new versioned Ribbon contract—never silently change a
   published schema or immutable audit record;
4. keep old records readable and label compatibility aliases explicitly; they
   cannot create a second authority ledger or a second implementation path;
5. update conformance tests, examples, diagnostics, backup/restore, migrations,
   and packaged schemas together; and
6. reject new unqualified uses of `sidecar` outside compatibility and historical
   sections after the migration lands.

Because MGB is pre-1.0, the migration may choose a loudly documented breaking
public rename instead of carrying a long-lived alias. That choice belongs to
the migration review; the architectural decision does not pre-authorize an
unsafe database rewrite or ambiguous dual naming.

## Non-goals

Ribbon is not the product name, a marketplace, dynamic in-process plugin
loading, arbitrary HTTP, raw shell access, or a claim that all provider classes
share one protocol. It is the canonical name for the narrow external adapter
boundary already established by MGB's capability-provider architecture.
