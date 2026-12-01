# SAFE-ELEC and AUTO IoT PRO — project boundary and scale-readiness audit

Status: preparation only; no production schema, device or firmware changed.
Branch: scale-readiness-audit-20261202

## Product ownership boundary
SAFE-ELEC owns electrical safety sites, device credentials, device registry, readings, telemetry, relay states, commands, events, firmware authorizations, OTA state and safety alerts. Its tables are the `safe_elec_*` domain, including explicit mapping records where integration with IoT Core is required.

AUTO IoT PRO owns its own projects, devices, commands and telemetry in the `iot_core_*` domain. SAFE-ELEC may link a device through an explicit mapping/authorization record; it must not silently assume that every IoT Core device is a SAFE-ELEC device.

The products currently share a Mini Server deployment and the inspected Supabase project with JARVIS. Shared hosting does not grant shared data ownership. JARVIS must access either product through explicit authenticated API scopes, not unrestricted table access.

## Evidence observed
- The Mini Server code has dedicated SAFE-ELEC project lookup, device credential validation, telemetry persistence and an optional IoT Core mapping boundary.
- Device token validation supports SHA-256 hash comparison with constant-time comparison for database-backed credentials.
- The current code also contains a hard-coded fallback Flask secret and demo user/password records. These are critical cleanup items; remove them only with a compatible migration and explicit secret rotation/rollout plan.
- Device registry synchronization reads records into an in-memory list and has no explicit pagination in the inspected path. This is a scale and restart-consistency risk.
- The shared Supabase project includes both `safe_elec_*` and `iot_core_*` tables; RLS is enabled on inspected tables, but many have no policies. Verify grants, server-only access and every API path before concluding they are protected.
- The exact table catalog, foreign keys, project_id/device_id ownership predicates and firmware authorization relationships must be reconciled with migrations and all code references.

## Required work before production rollout
1. Keep SAFE-ELEC and AUTO IoT PRO as separate logical tenants/domains with explicit project IDs and ownership checks at every read/write.
2. Prove device isolation: device A cannot read or command device B; project A cannot access project B; SAFE-ELEC cannot adopt an IoT Core device without an authorized mapping.
3. Remove demo credentials and fallback secrets through a staged compatibility plan; rotate secrets in the hosting environment and invalidate old credentials safely.
4. Add pagination and bounded batch sizes to registry and telemetry queries; avoid loading the entire device fleet into process memory.
5. Make device command delivery durable and idempotent; record command state, expiry, acknowledgement, retries and audit evidence.
6. Verify telemetry retention, indexes, partitioning options and bounded aggregation before high-volume rollout.
7. Add tests for invalid/revoked tokens, replay, cross-device access, cross-project access, unauthorized firmware handoff, relay fail-safe behavior and restart recovery.
8. Verify backup/restore and a safe firmware rollback procedure before OTA changes.
9. Run the service test suite and Buildkite pipeline. Do not claim scale readiness without load-test evidence and measured instance/database limits.

## Non-negotiable safety rules
- Never send a relay command, change electrical safety thresholds, authorize firmware or perform OTA during this preparation work.
- Do not commit device tokens, Flask secret, SMTP/LINE credentials, Supabase service-role key or customer/device PII.
- Do not change Production tables, secrets, Render configuration or firmware in this branch.
- Shared Mini Server deployment must retain strict SAFE-ELEC vs AUTO IoT PRO authorization and data boundaries.

## Current completion state
This document records the verified current-state observations and work plan. It does not claim that credentials were rotated, code was fixed, devices were tested, migrations applied or scale tests passed.
