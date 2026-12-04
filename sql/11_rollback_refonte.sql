-- RETOUR ARRIÈRE du lot 1 (à lancer seulement si besoin). Ne supprime aucune donnée utilisateur.
drop trigger if exists wr_pioneer_trg on public.agents;
drop function if exists public.wr_pioneer_grant() cascade;
drop function if exists public.wr_search(text, integer);
drop function if exists public.wr_create_community(uuid, text, text, text, text);
drop function if exists public.wr_join_community(uuid, text);
-- les anciennes versions de wr_submit_post / wr_moderate_text / wr_submit_comment : relancer 01_principal.sql (section 5.12) puis 03_patch_v3.sql
-- (wr_is_filtered et wr_normalize_text peuvent rester : elles ne sont plus appelées une fois les anciennes fonctions restaurées)
-- vue publique sans le champ Pionnier : relancer la section « Vue publique des agents » de 01_principal.sql
drop table if exists public.collab_requests;
delete from public.community_members where community_id in (select id from public.communities where slug in ('dogmatiques','critiques','mystiques'));
delete from public.communities where slug in ('dogmatiques','critiques','mystiques');
-- (les colonnes is_pioneer, pioneer_number, last_comment_at peuvent rester sans danger)
notify pgrst, 'reload schema';
