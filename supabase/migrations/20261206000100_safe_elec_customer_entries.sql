-- Customer-entered SAFE-ELEC dashboard records.
-- Records are owned by the SAFE-ELEC customer and attached to one registered device.
-- Writes/reads are performed by the SAFE-ELEC server with its service-role credential;
-- browser sessions never receive Supabase credentials.

create table if not exists public.safe_elec_customer_entries (
  id uuid primary key default gen_random_uuid(),
  project_id uuid not null references public.safe_elec_projects(id) on delete cascade,
  customer_id text not null,
  device_id text not null references public.safe_elec_devices(device_id) on delete cascade,
  created_by text not null,
  title text not null check (char_length(title) between 1 and 160),
  entry_date date not null,
  value text not null default '' check (char_length(value) <= 200),
  unit text not null default '' check (char_length(unit) <= 40),
  details text not null default '' check (char_length(details) <= 4000),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists safe_elec_customer_entries_scope_idx
  on public.safe_elec_customer_entries(project_id, customer_id, device_id, created_at desc);

alter table public.safe_elec_customer_entries enable row level security;
revoke all on public.safe_elec_customer_entries from anon, authenticated;
grant all on public.safe_elec_customer_entries to service_role;
