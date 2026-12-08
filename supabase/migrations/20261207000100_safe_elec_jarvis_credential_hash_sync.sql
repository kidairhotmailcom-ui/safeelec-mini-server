-- Keep a one-generation credential grace hash during JARVIS-controlled rotation.
-- Plaintext device tokens remain only in JARVIS Vault and the firmware image.
alter table public.safe_elec_device_credentials
  add column if not exists previous_token_hash text;

do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conname = 'safe_elec_device_credentials_previous_token_hash_check'
      and conrelid = 'public.safe_elec_device_credentials'::regclass
  ) then
    alter table public.safe_elec_device_credentials
      add constraint safe_elec_device_credentials_previous_token_hash_check
      check (previous_token_hash is null or previous_token_hash ~ '^[0-9a-f]{64}$');
  end if;
end
$$;
