-- Customer-entered SAFE-ELEC records, one editable record per zone and device.
-- MASTER and BACKUP use the same schema; device_id keeps their records independent.
-- Legacy append-only rows are preserved under unique legacy zone keys.
create table if not exists public.safe_elec_customer_entries (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.safe_elec_projects(id) on delete cascade,
  customer_id text not null,
  device_id text not null references public.safe_elec_devices(device_id) on delete cascade,
  zone_id text,
  created_by text not null,
  title text not null check (char_length(title) between 1 and 160),
  entry_date date not null,
  value text not null default '' check (char_length(value) <= 200),
  unit text not null default '' check (char_length(unit) <= 40),
  details text not null default '' check (char_length(details) <= 4000),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

alter table public.safe_elec_customer_entries
  add column if not exists zone_id text;

update public.safe_elec_customer_entries
set zone_id = 'legacy-' || id::text
where zone_id is null;

alter table public.safe_elec_customer_entries
  alter column zone_id set not null;

do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conname = 'safe_elec_customer_entries_device_zone_unique'
      and conrelid = 'public.safe_elec_customer_entries'::regclass
  ) then
    alter table public.safe_elec_customer_entries
      add constraint safe_elec_customer_entries_device_zone_unique
      unique (project_id, customer_id, device_id, zone_id);
  end if;
end $$;

create index if not exists safe_elec_customer_entries_scope_idx
  on public.safe_elec_customer_entries(project_id, customer_id, device_id, zone_id);

alter table public.safe_elec_customer_entries enable row level security;
revoke all on public.safe_elec_customer_entries from anon, authenticated;
grant all on public.safe_elec_customer_entries to service_role;
