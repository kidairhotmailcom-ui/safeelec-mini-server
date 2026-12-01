# SAFE-ELEC and AUTO IoT PRO — project boundary and scale-readiness audit

Status: preparation only; no production schema, device, firmware, Render setting or secret changed.
Branch: scale-readiness-audit-20261202

## Agreed target architecture

SAFE-ELEC and AUTO IoT PRO are two product entry points using the same Mini Server deployment and one shared Core Engine. They should follow the same lifecycle and API patterns. Product differences belong in explicit, versioned Sensor Profiles and product configuration—not duplicated server implementations.

A Sensor Profile defines the sensors and telemetry fields used by that product, units, validation, sampling expectations, thresholds/alerts and dashboard labels. Safety-critical SAFE-ELEC protections remain product-specific and must not be weakened or inherited by a general IoT profile.

Keep product identity and data isolation even while code is shared:
- Resolve each request to an explicit product key and project ID.
- Bind every device credential to one product/project/device.
- Keep device registry, telemetry, commands, events and ownership scoped to that product/project.
- Reject unknown profiles, unknown devices and cross-product/cross-project access by default.
- Keep the two product URLs as entry points to the same deployment; do not create another Render service or Supabase project for this preparation.

## Verified current implementation and deployment

- Render lists one active Mini Server web service: `safeelec-mini-server`, service ID `srv-dav7emrtqb8s739h4m70`, repository `kidairhotmailcom-ui/safeelec-mini-server`, branch `main`, Python runtime, Free plan.
- Its configured start command is `gunicorn --bind 0.0.0.0:$PORT main:app`. Therefore `main.py` is the active Flask entry point. The root `server.js` file is legacy Python/Flask code despite its `.js` extension and is not the configured Render entry point.
- The service record returned one Render URL: `https://safeelec-mini-server.onrender.com`. The Render service response did not expose a second custom domain, so the second product URL/domain still needs to be verified separately before host-based product routing can be implemented safely.
- `main.py` contains SAFE-ELEC device authentication, a SAFE-ELEC project lookup, device registry sync, telemetry persistence and SAFE-ELEC dashboard/control routes.
- AUTO IoT appears in the active `main.py` as a read-only JARVIS endpoint at `/api/jarvis/v1/auto-iot/health`. It reads `iot_core_projects`, `safe_elec_iot_core_mappings` and `iot_core_telemetry`; it does not currently provide a second complete product UI/API lifecycle in this repository.
- The active AUTO IoT endpoint reports `read_only: true`; the existing CircleCI configuration only smoke-tests this read-only integration endpoint with IoT Core deliberately unconfigured. This is not evidence that the full AUTO IoT product is implemented or hardware-tested.
- The active SAFE-ELEC code has a hard-coded fallback Flask secret and demo user/password records. These are critical security risks. Do not remove them blindly: prepare a backward-compatible authentication migration and rotate hosting secrets with an explicit rollout plan.
- SAFE-ELEC device registry synchronization reads the registry into process memory and the inspected request has no pagination. This is a scale and restart-consistency risk.
- The current code has one shared `TEMPLATE`/sensor model and product-specific SAFE-ELEC thresholds; a profile abstraction is not yet implemented. Do not map generic IoT readings into electrical safety fields unless the selected profile explicitly defines that mapping and units.

## Required implementation sequence (branch only)

1. Inventory all current routes, request payloads, field aliases, sensor calculations, alert/relay behavior, migrations and firmware contracts before refactoring.
2. Define a versioned Sensor Profile contract with explicit product key, profile ID/version, sensor key, unit, data type, validation range, display metadata and alert policy. Keep electrical protection rules isolated to SAFE-ELEC.
3. Extract shared device lifecycle, authentication boundary, telemetry normalization, online state and API response handling into a shared Core Engine without changing existing SAFE-ELEC payload compatibility.
4. Add product-specific SAFE-ELEC and AUTO IoT profiles. Unknown/missing profiles must fail closed; do not silently fall back to SAFE-ELEC.
5. Route the two product entry points to the same engine using verified host/domain configuration. Until the second URL is confirmed, do not invent a host name or implement hostname-based dispatch.
6. Keep data access tenant-scoped. Verify every query includes the correct project/product/device scope; explicit SAFE-ELEC↔IoT mapping is required wherever records are linked.
7. Add regression tests for legacy SAFE-ELEC payload compatibility, profile selection, sensor conversion/units, threshold isolation, invalid/revoked credentials, replay, cross-device and cross-project access, telemetry persistence failure, command authorization and restart recovery.
8. Add bounded pagination for registry and telemetry reads; do not rely on an unbounded in-memory fleet snapshot.
9. Review command durability, acknowledgement, expiry, idempotency, retries and audit trail. Preserve fail-safe relay behavior.
10. Run dependency checks, Python compile, Flask health smoke tests and the repository CI pipeline. Then test both product profiles with simulated payloads. Physical sensor, relay, firmware and OTA tests require hardware and must be reported separately.

## Existing security and database risks to resolve in a staged plan

- The shared Supabase project contains both `safe_elec_*` and `iot_core_*` domains. RLS enabled alone is not proof of isolation; verify grants, policy predicates, service-role usage and every server API path.
- SAFE-ELEC token validation supports SHA-256 hash comparison with constant-time comparison for database-backed credentials. Verify project scope is applied to credential lookup and not only project existence.
- The migration `20261121000100_safe_elec_native_data_tables.sql` creates explicit SAFE-ELEC project/device credential/telemetry records and an explicit IoT Core mapping. Review its data backfill and foreign-key changes against the live catalog before any migration is applied.
- Verify all project_id/device_id ownership predicates, foreign keys, indexes, RLS policies and SECURITY DEFINER grants against the live schema.
- Do not commit device tokens, Flask secret, SMTP/LINE credentials, Supabase service-role key or customer/device PII.

## Non-negotiable safety rules

- Never send a relay command, change electrical safety thresholds, authorize firmware or perform OTA during this preparation work.
- Do not change Production tables, secrets, Render configuration or firmware in this branch.
- Do not create a new Render service, Supabase project or paid preview environment.
- Shared code does not mean shared permissions or shared customer/device data.
- Do not claim the two product URLs are configured until both have been verified against the actual Render/domain configuration.

## Completion status

This is a verified current-state audit and implementation specification, not a code-completion claim. No shared Core Engine refactor, Sensor Profile implementation, production migration, secret rotation, hardware test or CI run was performed by this document update.
