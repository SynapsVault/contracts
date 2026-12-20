# Gas Optimization

This document describes the storage layout, TTL policy, and read-cost
characteristics of the SynapsVault contracts, and reconciles the guide with the
current code after the TTL-on-read changes.

## Storage layout

Each contract keeps its admin/version metadata in **instance** storage and its
per-record data (leases, plans, subscriptions) in **persistent** storage.

## TTL policy

The three contracts deliberately use **different** retention windows, because
their data has different value-over-time. All three share the same *shape*: a
**target** retention window (`BUMP`) and a **threshold** one day below it
(`BUMP_THRESH`) — an entry is only extended when its remaining live ledgers
drop below the threshold. The threshold is always strictly below the target so
a bump extends beyond the point that triggered it.

| Contract | Target (`BUMP`) | Threshold (`BUMP_THRESH`) | Notes |
| --- | --- | --- | --- |
| `vault-registry` | 30 days (`REGISTRY_TTL_DAYS * DAY_IN_LEDGERS`) | 29 days (`BUMP_AMOUNT - DAY_IN_LEDGERS`) | Registry entries are cheap to re-create and actively managed by creators. |
| `access-lease` | 90 days (`PERSISTENT_TTL`) | 89 days (`PERSISTENT_TTL - DAY`) | Leases represent paid access rights that must outlive the payment window. |
| `subscription` | 365 days (`BUMP = 365 * DAY`) | 364 days (`BUMP - DAY`) | Subscription records are long-lived billing anchors. |

Each contract's instance storage shares that contract's own persistent policy
(the `BUMP` / `BUMP_THRESH` pair above). There is **no** cross-contract
90-day default: the 90-day figure applies only to `access-lease`.

### TTL is extended on reads

Earlier revisions of this guide claimed that read paths never bump TTL and that
access checks perform no TTL bumps. **That is no longer accurate.** The current
code extends TTL on some read paths as well as write paths:

- `is_valid` / access-check paths load the lease and refresh its persistent TTL
  when the entry is below the threshold.
- `subscription` read paths behave differently per entrypoint (see the
  footprint examples below):
  - `get_subscription` loads and extends only the `DataKey::Sub` entry.
  - `is_active` reads only the `DataKey::Sub` entry and does **not** extend
    its TTL.
  - `get_plan` reads the `DataKey::Plan` entry directly and does **not**
    extend its TTL.

This keeps hot entries alive without requiring a separate write, at the cost of
additional persistent-entry touches per call (see footprint below).

### Simulated reads vs. submitted TTL extensions

Soroban distinguishes two things that both look like "reads" from the caller's
perspective:

1. **Simulated reads** — during transaction simulation the host reads storage to
   estimate resource usage. These reads do not persist any state change.
2. **Submitted TTL extensions** — when the transaction is actually submitted,
   any `extend_ttl` performed by the contract (including on read paths) is
   committed to the ledger and charged as a write footprint entry.

So a read-only call that touches a below-threshold entry will, on submission,
include that entry in the **write** footprint because of the TTL extension, even
though the contract logic only "read" the value. Simulation reflects this, but
callers should budget for the write entry rather than assuming a pure read.

## Footprint examples

The number of persistent entries touched depends on the entrypoint and on the
entry's distance from its TTL threshold.

### `access-lease`

| Call | Persistent entries touched |
| --- | --- |
| `is_valid` (lease below threshold) | lease entry (read + TTL write) |
| `is_valid` (lease above threshold) | lease entry (read only) |
| `grant` / `extend` | lease entry (read + write + TTL) |

### `vault-registry`

| Call | Persistent entries touched |
| --- | --- |
| `get` / `get_owner` | resource entry (read + TTL) |
| `register` | resource entry + index entry (write + TTL) |
| `list(start, limit)` | up to the bounded scan window of index + resource entries |

### `subscription`

The three read entrypoints each touch a different set of keys — none of them
loads *both* a plan and a subscription:

| Call | Persistent entries touched |
| --- | --- |
| `get_subscription` | `DataKey::Sub` only (read + TTL extension) |
| `is_active` | `DataKey::Sub` only (read only, no TTL extension) |
| `get_plan` | `DataKey::Plan` only (read only, no TTL extension) |

So a subscription read does **not** fetch and extend both a plan and a
subscription. `get_subscription` loads and extends only `DataKey::Sub`;
`is_active` only reads that key (without extending it); and `get_plan` reads
the plan entry directly (without extending it).

When an entry is above the refresh threshold, the read is a pure read and no
write footprint entry is added. When it is below the threshold, the TTL
extension adds a write footprint entry for that key.

## Guidance

- Budget for write footprint entries on read paths when entries may be near
  their TTL threshold.
- Keep hot entries refreshed so reads stay on the pure-read path.
- Do not assume a single persistent entry per hot call for `vault-registry`
  scans; `subscription` reads, by contrast, touch exactly one persistent key
  per entrypoint (`get_subscription` / `is_active` → `DataKey::Sub`;
  `get_plan` → `DataKey::Plan`).
- Remember the per-contract TTL windows differ: a "refreshed" entry is 30 days
  out for `vault-registry`, 90 days for `access-lease`, and 365 days for
  `subscription`.