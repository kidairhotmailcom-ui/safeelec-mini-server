# SAFE-ELEC and AUTO IoT PRO — project boundary and scale-readiness audit

Status: preparation only; no production schema, device, firmware, Render setting or secret changed.
Branch: scale-readiness-audit-20261202
Last verified: 2026-12-02

## Agreed target architecture

SAFE-ELEC and AUTO IoT PRO are two product entry points using the same Mini Server deployment and one shared Core Engine. They should follow the same lifecycle and API patterns. Product differences belong in explicit, versioned Sensor Profiles and product configuration—not duplicated server implementations.

A Sensor Profile defines the sensors and telemetry fields used by that product, units, validation, sampling expectations, thresholds/alerts and dashboard labels. Safety-critical SAFE-ELEC protections remain product-specific and must not be weakened or inherited by a general IoT profile.

Keep product identity and data isolation even while code is shared:
- Resolve each request to an explicit product key and project ID.
- Bind every device credential to one product/project/device.
- Keep device registry, telemetry, commands, events and ownership scoped to that product/project.
- Reject unknown profiles, unknown devices and cross-product/cross-project access by default.
- Preserve the existing two URLs and current deployment. Do not invent a host name, repoint a URL, create another Render service or create another Supabase project.

## Verified current implementation and deployment

- Render lists one active Mini Server web service: `safeelec-mini-server`, service ID `srv-dav7emrtqb8s739h4m70`, repository `kidairhotmailcom-ui/safeelec-mini-server`, branch `main`, Python runtime, Free plan.
- Its configured start command is `gunicorn --bind 0.0.0.0:$PORT main:app`. Therefore `main.py` is the active Flask entry point. The root `server.js` file is legacy Python/Flask code despite its `.js` extension and is not the configured Render entry point.
- Render service details expose `https://safeelec-mini-server.onrender.com`. Historical project context also contains the SAFE-ELEC GitHub Pages frontend `https://kidairhotmailcom-ui.github.io/safeelec-mini-server/`. Neither the repository search nor the Render service record establishes that either URL is an AUTO IoT-specific product URL. Preserve both; do not infer product routing from hostnames until the actual two-URL mapping is established.
- `main.py` contains SAFE-ELEC device authentication, SAFE-ELEC project lookup, device registry sync, telemetry persistence, SAFE-ELEC dashboard/control routes and the product-specific electrical safety calculations.
- AUTO IoT appears in the active `main.py` only as a read-only JARVIS endpoint at `/api/jarvis/v1/auto-iot/health`. The endpoint reads `iot_core_projects`, `safe_elec_iot_core_mappings` and `iot_core_telemetry`; it does not provide a complete AUTO IoT product lifecycle, product UI, profile selection, or an AUTO IoT telemetry ingestion route.
- The AUTO IoT endpoint reports `read_only: true`. It currently builds its device list from the SAFE-ELEC in-memory `devices` collection and enriches those SAFE-ELEC devices with IoT mapping/telemetry data. This is a read-only cross-system view, not proof of an independent AUTO IoT device registry or sensor profile.
- The repository's legacy `.circleci/config.yml` includes a smoke test for the read-only endpoint with the IoT project deliberately unconfigured. This is only a repository artifact, not evidence of a passing current CI run or the user's CI authority.
- The active SAFE-ELEC code has a hard-coded fallback Flask secret and demo user/password records. These are critical security risks. Do not remove them blindly: prepare a backward-compatible authentication migration and rotate hosting secrets with an explicit rollout plan.
- SAFE-ELEC device registry synchronization reads the registry into process memory and the inspected request has no pagination. This is a scale and restart-consistency risk.
- The current code has one shared `TEMPLATE`/sensor model and product-specific SAFE-ELEC thresholds; a versioned profile abstraction is not implemented. Do not map generic IoT readings into electrical safety fields unless the selected profile explicitly defines that mapping and units.

## Live shared Supabase evidence (read-only inspection, 2026-12-02)

- The existing shared Supabase project is `bhihjcstmamwoinmbfiy`; no database mutation was performed.
- `public.iot_core_projects` currently contains one active project: `safe-elec-v4-2`. No separate AUTO IoT PRO project key was present in the inspected project rows.
- `public.safe_elec_projects` contains the SAFE-ELEC project `safe-elec-v4-2`.
- `public.safe_elec_iot_core_mappings` contains two active mappings, for `SAFE-001` and `SAFE-001-BAK`, both scoped to SAFE-ELEC project `safe-elec-v4-2`. These records are SAFE-ELEC device mappings, not evidence of AUTO IoT product devices.
- `public.iot_core_telemetry` contains 2,839 rows for one distinct IoT device. The latest `received_at` at inspection was `2026-11-21 16:50:28+00`; this is historical data and does not prove a currently live device connection.
- The inspected IoT table set contains `iot_core_commands`, `iot_core_devices`, `iot_core_projects`, `iot_core_telemetry` and `safe_elec_iot_core_mappings`. No Sensor Profile table was present in this table-name inspection.
- Consequence: the current database state does not yet demonstrate an independently registered AUTO IoT PRO product/project, AUTO IoT device ownership, or its sensor configuration. Do not create a guessed project, attach SAFE-ELEC devices to AUTO IoT, or reuse SAFE-ELEC thresholds to make a green status.

## Required implementation sequence (isolated branch only)

1. Inventory all current routes, request payloads, field aliases, sensor calculations, alert/relay behavior, migrations and firmware contracts before refactoring.
2. Recover and document the exact existing two URL roles from actual project/deployment configuration. Preserve them unchanged; do not guess a domain or route by hostname until verified.
3. Identify the actual AUTO IoT product key, device IDs, sensor models/keys, units, payload format and product rules from existing project records, firmware and prior configuration. If these are not present, mark the implementation blocked rather than fabricate them.
4. Define a versioned Sensor Profile contract with explicit product key, profile ID/version, sensor key, unit, data type, validation range, display metadata and alert policy. Keep electrical protection rules isolated to SAFE-ELEC.
5. Extract shared device lifecycle, authentication boundary, telemetry normalization, online state and API response handling into a shared Core Engine without changing existing SAFE-ELEC payload compatibility.
6. Add product-specific SAFE-ELEC and AUTO IoT profiles. Unknown/missing profiles must fail closed; do not silently fall back to SAFE-ELEC.
7. Route the two existing entry points to the same engine only after their roles are verified. Keep product identity explicit in every request; do not use hostname as the only authorization boundary.
8. Keep data access tenant-scoped. Verify every query includes the correct project/product/device scope; explicit SAFE-ELEC↔IoT mapping is required wherever records are intentionally linked.
9. Add regression tests for legacy SAFE-ELEC payload compatibility, profile selection, sensor conversion/units, threshold isolation, invalid/revoked credentials, replay, cross-device and cross-project access, telemetry persistence failure, command authorization and restart recovery.
10. Add bounded pagination for registry and telemetry reads; do not rely on an unbounded in-memory fleet snapshot.
11. Review command durability, acknowledgement, expiry, idempotency, retries and audit trail. Preserve fail-safe relay behavior.
12. Run dependency checks, Python compile, Flask health smoke tests and the repository's currently authorized CI pipeline. Then test both product profiles with simulated payloads. Physical sensor, relay, firmware and OTA tests require hardware and must be reported separately.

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
- Do not claim the two product URLs are configured for product-specific routing until both roles have been verified.
- Do not claim AUTO IoT PRO is complete or connected solely because the JARVIS read-only endpoint returns HTTP 200.

## Completion status

This is a verified current-state audit and implementation specification, not a code-completion claim. No shared Core Engine refactor, Sensor Profile implementation, production migration, secret rotation, hardware test or current CI run was performed by this document update. The immediate blockers to a safe implementation are the missing verified AUTO IoT product/project/device/sensor contract and the unresolved mapping of the two existing URLs to product entry points. Production and all other products remain untouched.


### Additional device-registry evidence (read-only, 2026-12-02)

- `public.iot_core_devices` has two rows, both under project `safe-elec-v4-2`: `SAFE-001` (SAFE-ELEC MASTER, ESP32, status `online`) and `SAFE-001-BAK` (SAFE-ELEC BACKUP, ESP32, status `pending`). The records' last-seen timestamps are from 2026-11-21; they do not establish current device connectivity.
- No AUTO IoT-specific device key, product project, sensor model, capability profile or payload contract was found in these live rows or the accessible source repository search.
- The firmware directory currently contains only a README placeholder for OTA binaries; it does not supply an AUTO IoT sensor specification.

## User-confirmed architecture correction (2026-12-02)

This section supersedes any earlier wording in this audit that implied AUTO IoT PRO needs a separate IoT Core project.

- The user confirmed one shared project, one ESP32 MASTER + one ESP32 BACKUP pair, and two product systems: SAFE-ELEC and AUTO IoT PRO.
- Both product systems use the existing Mini Server and shared Core Engine. Product sensor profiles, readings, permissions and alert policies remain separate.
- The live database already contains one active IoT Core project (safe-elec-v4-2) and the two registered ESP32 roles (SAFE-001 MASTER and SAFE-001-BAK BACKUP). Both have existing SAFE-ELEC mappings. Their last-seen evidence is stale; it does not prove current hardware connectivity.
- Therefore, do not create a second project, Render service, Supabase project, or ESP device registration merely to represent AUTO IoT PRO.
- The previous AUTO IoT read-only route joined the SAFE-ELEC mapping table and iterated SAFE-ELEC's in-memory device list, which could expose electrical-specific readings as AUTO IoT data. This is a product-boundary defect, not a missing second project.
- The isolated implementation branch changes the AUTO IoT read-only snapshot to read the shared IoT Core device registry directly, validate the MASTER/BACKUP pairing, and return telemetry timestamps only. It does not return SAFE-ELEC sensor values, relay state, safety locks, or raw telemetry payloads.
- Sensor Profile IDs/specifications for the two products are still not present in the inspected device metadata or firmware folder. The branch reports whether a profile reference exists; it does not invent sensor types, units, payload fields, thresholds, or profile IDs.
- The exact second product URL/entry-point role remains unverified. Do not create a guessed domain or route.
- No Production database, Render settings, secrets, firmware, relay controls, or other products were changed. The code change is isolated to the feature branch and must pass its CircleCI validation before review.

## Isolated implementation and validation status

- Branch: fix/shared-iot-master-backup-product-boundary-20261202
- Change scope: active Flask AUTO IoT read-only route, shared IoT Core device registry query, MASTER/BACKUP pair validation, unit tests, and CircleCI test invocation.
- Safety boundary: the endpoint remains read-only and no sensor payload values are exposed until the relevant product Sensor Profile is explicitly assigned.
- CI status: CircleCI passed for the implementation and test commit 5ec16d3a4d1627d1e2afa2faea5a2329717d9785. This covers dependency installation, pip consistency, Python compilation, the new unit tests, and existing Flask smoke checks. It does not cover physical ESP connectivity, sensors, relay failover, firmware, OTA, or live production endpoint behavior.
- Completion remains blocked for full product acceptance testing until the two product Sensor Profile specifications and exact AUTO IoT PRO URL are verified. This does not block testing the shared project/device-pair registry path.

## Dual-product binding requirement (user clarification, 2026-12-02)

- The same existing ESP32 MASTER/BACKUP pair in one project must serve both product systems: SAFE-ELEC and AUTO IoT PRO. This is not a request for two projects or four ESP boards.
- Live device metadata currently declares neither a `product_systems` association nor per-product `sensor_profile_ids`. The separate `safe_elec_iot_core_mappings` table maps both ESP records to SAFE-ELEC only; it does not prove AUTO IoT PRO is linked.
- The isolated branch now reads optional `metadata.product_systems` and `metadata.sensor_profile_ids` from each existing IoT Core device record and reports per-device binding/profile-reference presence. It does not infer missing AUTO IoT links, expose profile payloads, or write metadata.
- Both ESPs must explicitly declare both product associations for `product_bindings.status` to become `complete`. Missing declarations remain `missing_or_unverified` (fail-closed).
- No database rows or metadata were changed. The next safe data step is to verify the intended product-binding representation against the existing project design, then populate only the missing AUTO IoT association with explicit approval; do not add a new table or project by default.
- The two product-specific sensor profile specifications and exact AUTO IoT URL mapping remain unverified. No profile IDs, sensors, units, payload fields, or URLs have been invented.
## Latest isolated validation

- CircleCI `ci/circleci: validate-python-server` passed on branch HEAD `446ef5bb1180194f05a2ec0dddfcff2041036e1f` after the dual-product binding checks were added.
- The test suite covers the shared project registry read, valid MASTER/BACKUP pairing, invalid backup peer rejection, both product bindings, missing AUTO IoT binding fail-closed behavior, and exclusion of SAFE-ELEC sensor/relay fields from the AUTO IoT endpoint.
- This remains software-only validation. The PR is intentionally still draft and unmerged; there has been no Production deploy or live ESP/failover test.
## Approved metadata-only binding update (2026-12-02)

- The user explicitly approved updating only the existing `metadata` field for the two registered ESP records in the existing project.
- `SAFE-001` (MASTER) and `SAFE-001-BAK` (BACKUP) now both declare `metadata.product_systems = ["safe_elec", "auto_iot_pro"]`.
- Existing metadata keys were preserved, including the BACKUP `partner_device_key = SAFE-001`; no device rows were created or deleted.
- Read-back verification confirmed both records now carry both product associations. MASTER remains `online`; BACKUP remains `pending`.
- `metadata.sensor_profile_ids` remains absent/null on both devices. This update declares product association only; it does not invent Sensor Profile IDs or sensor specifications.
- No firmware, relay, OTA, threshold, credentials, Render configuration, schema, new project, or other product was changed.
- The feature branch CircleCI check remains green. The PR remains draft/unmerged, and no Production Render deployment has been made; the new endpoint code therefore has not yet been released to serve this metadata.