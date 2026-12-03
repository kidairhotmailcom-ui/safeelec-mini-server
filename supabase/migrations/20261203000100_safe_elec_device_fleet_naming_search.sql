-- Fleet-scale SAFE-ELEC device naming and searchable inventory.
-- Existing devices receive their device_id as a stable initial display name.
alter table public.safe_elec_devices add column if not exists device_name text;
update public.safe_elec_devices set device_name = device_id where device_name is null or btrim(device_name) = '';
alter table public.safe_elec_devices alter column device_name set default '';
alter table public.safe_elec_devices alter column device_name set not null;
alter table public.safe_elec_devices add column if not exists installation_status text;
update public.safe_elec_devices set installation_status = case when last_seen is null then 'awaiting_installation' else 'installed' end where installation_status is null;
alter table public.safe_elec_devices alter column installation_status set default 'awaiting_installation';
alter table public.safe_elec_devices alter column installation_status set not null;
alter table public.safe_elec_devices drop constraint if exists safe_elec_devices_installation_status_check;
alter table public.safe_elec_devices add constraint safe_elec_devices_installation_status_check check (installation_status in ('awaiting_installation','installed','retired'));
create index if not exists safe_elec_devices_installation_status_idx on public.safe_elec_devices (installation_status);

-- Trigram indexes support substring search used by the fleet API.
create extension if not exists pg_trgm;

create or replace function public.safe_elec_assign_device_name()
returns trigger language plpgsql set search_path = public as $$
begin
  if new.device_name is null or btrim(new.device_name) = '' then
    new.device_name := new.device_id;
  end if;
  return new;
end;
$$;
drop trigger if exists safe_elec_assign_device_name on public.safe_elec_devices;
create trigger safe_elec_assign_device_name
before insert or update of device_id, device_name on public.safe_elec_devices
for each row execute function public.safe_elec_assign_device_name();

create index if not exists safe_elec_devices_name_trgm_idx
  on public.safe_elec_devices using gin (device_name gin_trgm_ops);
create index if not exists safe_elec_devices_id_trgm_idx
  on public.safe_elec_devices using gin (device_id gin_trgm_ops);
create index if not exists safe_elec_devices_site_idx
  on public.safe_elec_devices (site_name);
create index if not exists safe_elec_devices_last_seen_idx
  on public.safe_elec_devices (last_seen desc);
create index if not exists safe_elec_devices_created_id_idx
  on public.safe_elec_devices (created_at, device_id);


-- Keep all SAFE-ELEC registry and telemetry tables private to the server.
alter table public.safe_elec_projects enable row level security;
alter table public.safe_elec_devices enable row level security;
alter table public.safe_elec_device_credentials enable row level security;
alter table public.safe_elec_iot_core_mappings enable row level security;
alter table public.safe_elec_telemetry enable row level security;

-- These tables are accessed only by the trusted server using service_role.
-- RLS remains enabled; remove broad API-role table grants as defense in depth.
revoke all on table
  public.safe_elec_projects,
  public.safe_elec_devices,
  public.safe_elec_device_credentials,
  public.safe_elec_iot_core_mappings,
  public.safe_elec_telemetry,
  public.safe_elec_commands,
  public.safe_elec_events,
  public.safe_elec_firmware_authorizations,
  public.safe_elec_firmware_entitlements,
  public.safe_elec_firmware_events,
  public.safe_elec_ota_status,
  public.safe_elec_readings,
  public.safe_elec_relay_states
from public, anon, authenticated;
grant all on table
  public.safe_elec_projects,
  public.safe_elec_devices,
  public.safe_elec_device_credentials,
  public.safe_elec_iot_core_mappings,
  public.safe_elec_telemetry,
  public.safe_elec_commands,
  public.safe_elec_events,
  public.safe_elec_firmware_authorizations,
  public.safe_elec_firmware_entitlements,
  public.safe_elec_firmware_events,
  public.safe_elec_ota_status,
  public.safe_elec_readings,
  public.safe_elec_relay_states
to service_role;

-- SAFE-ELEC owns the device registry. IoT Core mappings are optional bridges.
alter table public.safe_elec_devices add column if not exists project_id uuid;

do $$
declare
  v_active_projects integer;
begin
  select count(*) into v_active_projects
    from public.safe_elec_projects where status = 'active';

  -- Abort on any device mapped to more than one SAFE-ELEC project.
  if exists (
    select 1 from public.safe_elec_iot_core_mappings
     where mapping_status = 'active'
     group by device_id
    having count(distinct safe_elec_project_id) > 1
  ) then
    raise exception 'SAFE_ELEC_DEVICE_HAS_AMBIGUOUS_PROJECT_MAPPINGS';
  end if;

  -- Backfill only from one unambiguous project mapping per device.
  update public.safe_elec_devices d
     set project_id = m.project_id
    from (
      select device_id, min(safe_elec_project_id::text)::uuid as project_id
        from public.safe_elec_iot_core_mappings
       where mapping_status = 'active'
       group by device_id
      having count(distinct safe_elec_project_id) = 1
    ) m
   where d.device_id = m.device_id and d.project_id is null;

  -- Never attach a native device to an inactive project.
  if exists (
    select 1
      from public.safe_elec_devices d
      left join public.safe_elec_projects p
        on p.id = d.project_id and p.status = 'active'
     where d.project_id is not null and p.id is null
  ) then
    raise exception 'SAFE_ELEC_DEVICE_PROJECT_NOT_ACTIVE';
  end if;

  -- Unmapped legacy devices can be assigned only when exactly one active
  -- SAFE-ELEC project exists. Never guess in a multi-project installation.
  if exists (select 1 from public.safe_elec_devices where project_id is null) then
    if v_active_projects <> 1 then
      raise exception 'SAFE_ELEC_DEVICE_PROJECT_BACKFILL_AMBIGUOUS';
    end if;
    update public.safe_elec_devices d
       set project_id = p.id
      from public.safe_elec_projects p
     where d.project_id is null and p.status = 'active';
  end if;
end $$;

alter table public.safe_elec_devices
  alter column project_id set not null;
alter table public.safe_elec_devices
  drop constraint if exists safe_elec_devices_project_id_fkey;
alter table public.safe_elec_devices
  add constraint safe_elec_devices_project_id_fkey
  foreign key (project_id) references public.safe_elec_projects(id);
create index if not exists safe_elec_devices_project_created_idx
  on public.safe_elec_devices (project_id, created_at, device_id);
create index if not exists safe_elec_devices_project_status_seen_idx
  on public.safe_elec_devices (project_id, installation_status, last_seen desc);
create unique index if not exists safe_elec_devices_project_device_uidx
  on public.safe_elec_devices (project_id, device_id);

-- Enforce project/device consistency in every telemetry row and optional IoT mapping.
-- Existing mismatches abort the migration; they are never silently reassigned.
do $$
begin
  if exists (
    select 1
      from public.safe_elec_telemetry t
      left join public.safe_elec_devices d
        on d.project_id = t.project_id and d.device_id = t.device_id
     where d.device_id is null
  ) then
    raise exception 'SAFE_ELEC_TELEMETRY_PROJECT_DEVICE_MISMATCH';
  end if;

  if exists (
    select 1
      from public.safe_elec_iot_core_mappings m
      left join public.safe_elec_devices d
        on d.project_id = m.safe_elec_project_id and d.device_id = m.device_id
     where d.device_id is null
  ) then
    raise exception 'SAFE_ELEC_IOT_MAPPING_PROJECT_DEVICE_MISMATCH';
  end if;
end $$;

alter table public.safe_elec_telemetry
  drop constraint if exists safe_elec_telemetry_project_device_fkey;
alter table public.safe_elec_telemetry
  add constraint safe_elec_telemetry_project_device_fkey
  foreign key (project_id, device_id)
  references public.safe_elec_devices (project_id, device_id);

alter table public.safe_elec_iot_core_mappings
  drop constraint if exists safe_elec_iot_mappings_project_device_fkey;
alter table public.safe_elec_iot_core_mappings
  add constraint safe_elec_iot_mappings_project_device_fkey
  foreign key (safe_elec_project_id, device_id)
  references public.safe_elec_devices (project_id, device_id);

create index if not exists safe_elec_telemetry_project_device_received_idx
  on public.safe_elec_telemetry (project_id, device_id, received_at desc);
create index if not exists safe_elec_iot_mappings_project_device_idx
  on public.safe_elec_iot_core_mappings (safe_elec_project_id, device_id);

create or replace function public.safe_elec_validate_device_project()
returns trigger language plpgsql set search_path = public as $$
begin
  if new.project_id is null then
    select id into new.project_id
      from public.safe_elec_projects
     where project_key = current_setting('app.safe_elec_project_key', true)
       and status = 'active'
     limit 1;
  end if;
  if new.project_id is null or not exists (
    select 1 from public.safe_elec_projects
     where id = new.project_id and status = 'active'
  ) then
    raise exception 'SAFE_ELEC_DEVICE_PROJECT_NOT_ACTIVE';
  end if;
  return new;
end;
$$;
drop trigger if exists safe_elec_validate_device_project on public.safe_elec_devices;
create trigger safe_elec_validate_device_project
before insert or update of project_id on public.safe_elec_devices
for each row execute function public.safe_elec_validate_device_project();

-- Credential provisioning is project-scoped and no longer limited to two hard-coded IDs.
create or replace function public.provision_safe_elec_device_credential(p_project_key text,p_device_key text,p_expected_role text,p_token_hash text)
returns table(device_key text,role text) language plpgsql security definer set search_path=public as $$
declare v_project_id uuid; v_site_type text; v_role text;
begin
 if p_project_key is null or btrim(p_project_key) = ''
 or p_device_key is null or btrim(p_device_key) = ''
 or p_expected_role is null or p_expected_role not in ('master','backup','standalone')
 or p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
   raise exception 'INVALID_SAFE_ELEC_CREDENTIAL_REQUEST';
 end if;
 select id into v_project_id from public.safe_elec_projects
  where project_key=p_project_key and status='active';
 if v_project_id is null then raise exception 'SAFE_ELEC_PROJECT_NOT_ACTIVE'; end if;
 select site_type into v_site_type from public.safe_elec_devices
  where device_id=p_device_key and project_id=v_project_id;
 if not found then raise exception 'SAFE_ELEC_DEVICE_NOT_REGISTERED'; end if;
 v_role := case when v_site_type='main' then 'master' when v_site_type='backup' then 'backup' else 'standalone' end;
 if v_role <> p_expected_role then raise exception 'SAFE_ELEC_DEVICE_ROLE_MISMATCH'; end if;
 insert into public.safe_elec_device_credentials(device_id,token_hash,is_active,rotated_at,updated_at)
 values(p_device_key,p_token_hash,true,now(),now())
 on conflict(device_id) do update set token_hash=excluded.token_hash,is_active=true,rotated_at=now(),updated_at=now();
 return query select p_device_key,v_role;
end; $$;
revoke all on function public.provision_safe_elec_device_credential(text,text,text,text) from public,anon,authenticated;
grant execute on function public.provision_safe_elec_device_credential(text,text,text,text) to service_role;
