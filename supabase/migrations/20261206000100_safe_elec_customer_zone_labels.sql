-- Customer-managed names for relay zones Z1-Z6.
-- One set per customer is shared by MASTER and BACKUP devices.
create table if not exists public.safe_elec_zone_labels (
  customer_id text not null,
  zone text not null check (zone in ('z1','z2','z3','z4','z5','z6')),
  label text not null check (char_length(btrim(label)) between 1 and 80),
  updated_by text not null,
  updated_at timestamptz not null default now(),
  primary key (customer_id, zone)
);
create index if not exists safe_elec_zone_labels_customer_idx
  on public.safe_elec_zone_labels (customer_id);
