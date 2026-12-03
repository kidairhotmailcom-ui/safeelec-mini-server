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

-- Credential provisioning is project-scoped and no longer limited to two hard-coded IDs.
create or replace function public.provision_safe_elec_device_credential(p_project_key text,p_device_key text,p_expected_role text,p_token_hash text)
returns table(device_key text,role text) language plpgsql security definer set search_path=public as $$
declare v_site_type text; v_role text;
begin
 if p_project_key is null or btrim(p_project_key) = ''
 or p_device_key is null or btrim(p_device_key) = ''
 or p_expected_role is null or p_expected_role not in ('master','backup','standalone')
 or p_token_hash is null or p_token_hash !~ '^[0-9a-f]{64}$' then
   raise exception 'INVALID_SAFE_ELEC_CREDENTIAL_REQUEST';
 end if;
 if not exists(select 1 from public.safe_elec_projects where project_key=p_project_key and status='active') then
   raise exception 'SAFE_ELEC_PROJECT_NOT_ACTIVE';
 end if;
 select site_type into v_site_type from public.safe_elec_devices where device_id=p_device_key;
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
 then
   raise exception 'INVALID_SAFE_ELEC_CREDENTIAL_REQUEST';
 end if;
 if not exists(select 1 from public.safe_elec_projects where project_key=p_project_key and status='active') then
   raise exception 'SAFE_ELEC_PROJECT_NOT_ACTIVE';
 end if;
 select site_type into v_site_type from public.safe_elec_devices where device_id=p_device_key;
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
