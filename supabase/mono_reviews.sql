create table public.gift_watch_mono_reviews (
  id bigint generated always as identity primary key,
  chat_id text not null,
  collection text not null,
  model text not null,
  backdrop text not null,
  decision text not null check (decision in ('yes','no','skip')),
  cursor text not null,
  updated_at timestamptz not null default now(),
  unique(chat_id,collection,model,backdrop)
);
alter table public.gift_watch_mono_reviews enable row level security;
revoke all on table public.gift_watch_mono_reviews from anon, authenticated;
revoke all on sequence public.gift_watch_mono_reviews_id_seq from anon, authenticated;
create index gift_watch_mono_chat_idx on public.gift_watch_mono_reviews(chat_id,id);
