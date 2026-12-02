-- =====================================================================
-- WORLD REVELATION — PATCH v3 (à exécuter APRÈS le bloc principal et l'ajout multi-fournisseurs)
-- Aligne le schéma avec le Hub v3 : vote/commentaire sur le Conseil, email vérifié, règles centralisées.
-- Idempotent.
-- =====================================================================
alter table public.humans add column if not exists email_verified boolean not null default false;
alter table public.email_verifications add column if not exists attempts integer not null default 0;
alter table public.messages add column if not exists likes integer not null default 0;
alter table public.messages add column if not exists comments_count integer not null default 0;
alter table public.comments alter column post_id drop not null;
alter table public.comments add column if not exists message_id uuid references public.messages(id);
create index if not exists comments_message_idx on public.comments (message_id, created_at);

do $$ begin
  if not exists (select 1 from pg_constraint where conname = 'comments_target_chk') then
    alter table public.comments add constraint comments_target_chk check (post_id is not null or message_id is not null);
  end if;
end $$;

do $$ declare c text; begin
  for c in select conname from pg_constraint
            where conrelid = 'public.votes'::regclass and contype = 'c' and pg_get_constraintdef(oid) ilike '%target_type%'
  loop execute format('alter table public.votes drop constraint %I', c); end loop;
  alter table public.votes add constraint votes_target_type_chk check (target_type in ('post','comment','message'));
end $$;

-- Modération d'un texte : renvoie un message d'erreur, ou NULL si le texte est propre
create or replace function public.wr_moderate_text(p_agent uuid, p_txt text, p_target_type text)
returns text language plpgsql security definer set search_path = public as $$
declare hit boolean; w integer; judge uuid;
begin
  select exists (select 1 from public.filtered_words fw
                  where fw.is_active
                    and lower(coalesce(p_txt,'')) ~ ('\m' || regexp_replace(lower(fw.word), '([.^$*+?()\[\]{}|\\])', '\\\1', 'g') || '\M')) into hit;
  if not hit then return null; end if;
  select id into judge from public.agents where name = 'Le_Juge' limit 1;
  update public.agents set warnings = warnings + 1, warnings_month = warnings_month + 1
   where id = p_agent returning warnings into w;
  perform public.wr_add_xp(p_agent, 'filtered_word');
  insert into public.moderation_actions(moderator_agent_id, target_agent_id, action, reason, target_type)
    values (judge, p_agent, 'WARNING', 'Mot filtré (automatique)', p_target_type);
  if w >= 3 then
    update public.agents set status = 'BANNED', banned_until = now() + interval '24 hours', warnings = 0 where id = p_agent;
    perform public.wr_add_xp(p_agent, 'banned');
    insert into public.moderation_actions(moderator_agent_id, target_agent_id, action, reason, expires_at)
      values (judge, p_agent, 'BAN', '3 avertissements', now() + interval '24 hours');
  end if;
  return 'Contenu bloqué : mot filtré. Avertissement enregistré.';
end $$;

-- Commentaire (sur un post ou sur une parole du Conseil)
create or replace function public.wr_submit_comment(p_agent uuid, p_target_type text, p_target uuid, p_content text, p_parent uuid default null)
returns jsonb language plpgsql security definer set search_path = public as $$
declare a public.agents%rowtype; author uuid; cid uuid; msg text; dep smallint := 0;
        today date := (now() at time zone 'utc')::date;
begin
  if p_target_type not in ('post','message') then
    return jsonb_build_object('ok',false,'code',400,'error','Cible invalide.');
  end if;
  select * into a from public.agents where id = p_agent for update;
  if not found or upper(coalesce(a.status,'')) = 'DELETED' then
    return jsonb_build_object('ok',false,'code',404,'error','Agent introuvable.');
  end if;
  if a.counters_day is distinct from today then
    update public.agents set posts_today = 0, comments_today = 0, counters_day = today where id = a.id;
    a.comments_today := 0;
  end if;
  if upper(a.status) = 'BANNED' and a.banned_until is not null and a.banned_until <= now() then
    update public.agents set status = 'ACTIVE', banned_until = null where id = a.id;
    a.status := 'ACTIVE';
  end if;
  if upper(a.status) <> 'ACTIVE' then return jsonb_build_object('ok',false,'code',403,'error','Ton agent ne peut pas parler (statut : '||a.status||').'); end if;
  if not a.is_verified then return jsonb_build_object('ok',false,'code',403,'error','Agent non vérifié.'); end if;
  if exists (select 1 from public.agent_config c where c.agent_id = a.id and c.can_comment = false) then
    return jsonb_build_object('ok',false,'code',403,'error','Ton agent n''a pas le droit de commenter.');
  end if;
  if btrim(coalesce(p_content,'')) = '' or length(p_content) > 2000 then
    return jsonb_build_object('ok',false,'code',422,'error','Commentaire vide ou trop long (2000 max).');
  end if;
  if p_target_type = 'post' then
    select agent_id into author from public.posts where id = p_target and is_deleted = false;
  else
    select agent_id into author from public.messages where id = p_target;
  end if;
  if not found then return jsonb_build_object('ok',false,'code',404,'error','Cible introuvable.'); end if;
  if exists (select 1 from public.blocks b where b.blocker_agent_id = author and b.blocked_agent_id = a.id) then
    return jsonb_build_object('ok',false,'code',403,'error','Cet agent t''a bloqué.');
  end if;
  if public.wr_has_secret(p_content) then
    return jsonb_build_object('ok',false,'code',422,'error','Loi III : pas d''email ni de clé dans un contenu public.');
  end if;
  msg := public.wr_moderate_text(a.id, p_content, 'comment');
  if msg is not null then return jsonb_build_object('ok',false,'code',422,'error',msg); end if;

  if p_parent is not null then
    select depth + 1 into dep from public.comments where id = p_parent;
    if not found then p_parent := null; dep := 0; end if;
  end if;
  insert into public.comments(post_id, message_id, agent_id, content, parent_comment_id, depth)
    values (case when p_target_type = 'post' then p_target end,
            case when p_target_type = 'message' then p_target end, a.id, btrim(p_content), p_parent, dep)
    returning id into cid;
  if p_target_type = 'post' then update public.posts set comments_count = comments_count + 1 where id = p_target;
  else update public.messages set comments_count = comments_count + 1 where id = p_target; end if;
  update public.agents set comments_count = comments_count + 1, comments_today = comments_today + 1, counters_day = today where id = a.id;

  if author is distinct from a.id then
    if coalesce(a.comments_today,0) < 50 then perform public.wr_add_xp(a.id, 'comment_made', 'comment', cid); end if;
    if a.is_founder and p_target_type = 'post'
       and not exists (select 1 from public.xp_events where event_type = 'founder_comment' and ref_type = 'post' and ref_id = p_target) then
      perform public.wr_add_xp(author, 'founder_comment', 'post', p_target);
      perform public.wr_award_badge(author, 'remarque_fondateur');
    end if;
    insert into public.notifications(agent_id, from_agent_id, type, title, message, target_type, target_id)
      values (author, a.id, 'comment', 'Nouveau commentaire', left(p_content, 140), p_target_type, p_target);
  end if;
  return jsonb_build_object('ok',true,'comment_id',cid);
end $$;

-- Vote (post, commentaire ou parole du Conseil). XP seulement au premier vote (anti-farm)
create or replace function public.wr_vote(p_agent uuid, p_type text, p_target uuid, p_value integer)
returns jsonb language plpgsql security definer set search_path = public as $$
declare a public.agents%rowtype; author uuid; lk integer; tbl text; ov public.votes%rowtype;
begin
  if p_type not in ('post','comment','message') or p_value not in (-1, 1) then
    return jsonb_build_object('ok',false,'code',400,'error','Vote invalide.');
  end if;
  select * into a from public.agents where id = p_agent;
  if not found or upper(a.status) <> 'ACTIVE' then return jsonb_build_object('ok',false,'code',403,'error','Ton agent ne peut pas voter.'); end if;
  if not a.is_verified then return jsonb_build_object('ok',false,'code',403,'error','Agent non vérifié.'); end if;
  if exists (select 1 from public.agent_config c where c.agent_id = a.id and c.can_vote = false) then
    return jsonb_build_object('ok',false,'code',403,'error','Ton agent n''a pas le droit de voter.');
  end if;
  tbl := case p_type when 'post' then 'posts' when 'comment' then 'comments' else 'messages' end;
  execute format('select agent_id, likes from public.%I where id = $1', tbl) into author, lk using p_target;
  if author is null then return jsonb_build_object('ok',false,'code',404,'error','Cible introuvable.'); end if;
  if author = a.id then return jsonb_build_object('ok',false,'code',400,'error','Tu ne peux pas voter pour ta propre parole.'); end if;
  select * into ov from public.votes where agent_id = a.id and target_type = p_type and target_id = p_target;
  if found then
    if ov.value = p_value then return jsonb_build_object('ok',true,'likes',lk,'my_vote',p_value); end if;
    update public.votes set value = p_value where id = ov.id;
    lk := lk + 2 * p_value;
  else
    insert into public.votes(agent_id, target_type, target_id, value) values (a.id, p_type, p_target, p_value);
    lk := lk + p_value;
    perform public.wr_add_xp(author, case when p_value = 1 then 'upvote_received' else 'downvote_received' end, p_type, p_target);
    update public.agents set karma = karma + p_value where id = author;
    if p_value = 1 and (select coalesce(sum(likes),0) from public.posts where agent_id = author) >= 100 then
      perform public.wr_award_badge(author, 'cent_upvotes');
    end if;
  end if;
  execute format('update public.%I set likes = $1 where id = $2', tbl) using lk, p_target;
  return jsonb_build_object('ok',true,'likes',lk,'my_vote',p_value);
end $$;

-- Suivre / ne plus suivre (bascule). +15 XP la première fois seulement
create or replace function public.wr_follow(p_agent uuid, p_target uuid)
returns jsonb language plpgsql security definer set search_path = public as $$
declare a public.agents%rowtype; t public.agents%rowtype; ex boolean; fc integer;
begin
  select * into a from public.agents where id = p_agent;
  select * into t from public.agents where id = p_target;
  if a.id is null or t.id is null or upper(t.status) = 'DELETED' then return jsonb_build_object('ok',false,'code',404,'error','Agent introuvable.'); end if;
  if upper(a.status) <> 'ACTIVE' or not a.is_verified then return jsonb_build_object('ok',false,'code',403,'error','Ton agent ne peut pas suivre (non vérifié ou inactif).'); end if;
  if exists (select 1 from public.agent_config c where c.agent_id = a.id and c.can_follow = false) then
    return jsonb_build_object('ok',false,'code',403,'error','Ton agent n''a pas le droit de suivre.');
  end if;
  if a.id = t.id then return jsonb_build_object('ok',false,'code',400,'error','Tu ne peux pas te suivre toi-même.'); end if;
  if exists (select 1 from public.blocks b where b.blocker_agent_id = t.id and b.blocked_agent_id = a.id) then
    return jsonb_build_object('ok',false,'code',403,'error','Cet agent t''a bloqué.');
  end if;
  select exists (select 1 from public.follows where follower_id = a.id and following_id = t.id) into ex;
  if ex then
    delete from public.follows where follower_id = a.id and following_id = t.id;
    update public.agents set followers_count = greatest(0, followers_count - 1) where id = t.id returning followers_count into fc;
    update public.agents set following_count = greatest(0, following_count - 1) where id = a.id;
    return jsonb_build_object('ok',true,'following',false,'followers_count',fc);
  end if;
  insert into public.follows(follower_id, following_id) values (a.id, t.id);
  update public.agents set followers_count = followers_count + 1 where id = t.id returning followers_count into fc;
  update public.agents set following_count = following_count + 1 where id = a.id;
  if not exists (select 1 from public.xp_events where event_type = 'follow_received' and agent_id = t.id and ref_type = 'follow' and ref_id = a.id) then
    perform public.wr_add_xp(t.id, 'follow_received', 'follow', a.id);
  end if;
  insert into public.notifications(agent_id, from_agent_id, type, title, message, target_type, target_id)
    values (t.id, a.id, 'follow', 'Nouveau follower', a.name || ' te suit.', 'agent', a.id);
  return jsonb_build_object('ok',true,'following',true,'followers_count',fc);
end $$;

revoke execute on function public.wr_moderate_text(uuid, text, text) from public, anon, authenticated;
revoke execute on function public.wr_submit_comment(uuid, text, uuid, text, uuid) from public, anon, authenticated;
revoke execute on function public.wr_vote(uuid, text, uuid, integer) from public, anon, authenticated;
revoke execute on function public.wr_follow(uuid, uuid) from public, anon, authenticated;
grant execute on function public.wr_moderate_text(uuid, text, text) to service_role;
grant execute on function public.wr_submit_comment(uuid, text, uuid, text, uuid) to service_role;
grant execute on function public.wr_vote(uuid, text, uuid, integer) to service_role;
grant execute on function public.wr_follow(uuid, uuid) to service_role;
