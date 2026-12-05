-- SAFE-ELEC internal shared service center. All access is through Flask server/service_role.
create table if not exists public.safe_elec_service_staff (
 username text primary key check(char_length(btrim(username)) between 3 and 80),
 password_hash text not null, display_name text not null,
 department text not null check(department in ('customer_service','technician')),
 is_active boolean not null default true,
 created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create table if not exists public.safe_elec_service_tickets (
 id uuid primary key default gen_random_uuid(), customer_id text not null, device_id text,
 subject text not null check(char_length(btrim(subject)) between 1 and 160),
 description text not null check(char_length(btrim(description)) between 1 and 5000),
 issue_type text not null default 'general' check(issue_type in ('general','device_failure','power','sensor','relay','other')),
 priority text not null default 'normal' check(priority in ('low','normal','high','urgent')),
 status text not null default 'new' check(status in ('new','triaged','in_progress','waiting_parts','resolved','closed')),
 assigned_department text not null default 'customer_service' check(assigned_department in ('customer_service','technician')),
 diagnosis text, internal_notes text, created_by text not null,
 created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index if not exists safe_elec_service_tickets_customer_idx on public.safe_elec_service_tickets(customer_id,created_at desc);
create index if not exists safe_elec_service_tickets_dept_idx on public.safe_elec_service_tickets(assigned_department,status,created_at desc);
create table if not exists public.safe_elec_service_knowledge (
 id uuid primary key default gen_random_uuid(), category text not null default 'general',
 title text not null check(char_length(btrim(title)) between 1 and 180),
 answer text not null check(char_length(btrim(answer)) between 1 and 10000),
 keywords text[] not null default '{}',
 audience text not null default 'both' check(audience in ('customer','internal','both')),
 published boolean not null default false, created_by text not null,
 created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index if not exists safe_elec_service_knowledge_idx on public.safe_elec_service_knowledge(published,audience,updated_at desc);
create table if not exists public.safe_elec_service_parts (
 id uuid primary key default gen_random_uuid(),
 ticket_id uuid references public.safe_elec_service_tickets(id) on delete set null,
 customer_id text, part_number text,
 item_name text not null check(char_length(btrim(item_name)) between 1 and 180),
 model text, quantity integer not null check(quantity between 1 and 100000),
 unit text not null default 'ชิ้น', estimated_unit_cost numeric(12,2) not null default 0 check(estimated_unit_cost>=0),
 supplier text, reason text not null,
 status text not null default 'requested' check(status in ('requested','approved','ordered','received','cancelled')),
 created_by text not null, created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index if not exists safe_elec_service_parts_status_idx on public.safe_elec_service_parts(status,created_at desc);
create index if not exists safe_elec_service_parts_ticket_idx on public.safe_elec_service_parts(ticket_id);
alter table public.safe_elec_service_staff enable row level security;
alter table public.safe_elec_service_tickets enable row level security;
alter table public.safe_elec_service_knowledge enable row level security;
alter table public.safe_elec_service_parts enable row level security;
revoke all on public.safe_elec_service_staff from anon,authenticated;
revoke all on public.safe_elec_service_tickets from anon,authenticated;
revoke all on public.safe_elec_service_knowledge from anon,authenticated;
revoke all on public.safe_elec_service_parts from anon,authenticated;
grant all on public.safe_elec_service_staff to service_role;
grant all on public.safe_elec_service_tickets to service_role;
grant all on public.safe_elec_service_knowledge to service_role;
grant all on public.safe_elec_service_parts to service_role;
