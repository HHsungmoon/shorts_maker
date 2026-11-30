-- 027 — 전 테이블을 워크스페이스로 가른다: workspace_id · 행 수준 보안 · 두 칸 외래키 (update_plan D18, 2026-11-30)
--
-- 격리 장치는 **행 수준 보안(RLS)** 이다(결정 10). SQL 이 43개 파일 377곳이고 전부 손으로 쓴 것이라, 쿼리마다
-- `workspace_id = %s` 를 적는 방식은 한 곳을 빠뜨리는 순간 조용히 샌다. 정책은 테이블에 걸리므로 새로 쓴 SQL 도
-- 빠뜨릴 수 없다 — 인증을 라우터 레벨로, 역할을 HTTP 메서드로 거는 것과 같은 판단이다.
--
-- 동작(db/store.py 가 짝이다):
--   · 앱은 `shorts` 로 접속하고 풀이 연결을 만들 때 `set role shorts_app` 한다. shorts 는 superuser 라 정책을
--     건너뛰지만 shorts_app 은 일반 역할이라 정책에 걸린다(로컬에서 확인했다)
--   · 연결을 빌릴 때 `app.workspace_id` 를 넣고 반납할 때 비운다. 비어 있으면 null 이 되어 어떤 행과도 같지 않다 —
--     🔴 워크스페이스를 안 넣은 연결은 **0행**이고 INSERT 는 정책이 거절한다(기본값이 null 이 되어 조건이 참이
--     아니다. 실측: "new row violates row-level security policy"). 닫힌 쪽으로 실패한다
--   · 마이그레이션 · 기동 때의 정리 · `sm db …` 는 역할을 바꾸지 않는 관리 연결(`store.admin`)로 돈다
--
-- 🔴 되돌리기 어렵다(컬럼 · 제약 · 정책이 26개 테이블에 붙는다). 운영에서는 돌리기 전에 덤프를 뜬다.

-- ① 앱 역할. 로그인하지 않는 역할이라 비밀번호가 하나 더 생기지 않는다.
--    역할은 DB 가 아니라 **서버(클러스터)** 의 것이다 — 테스트 DB 를 다시 만들어도 남아 있어서 있으면 건너뛴다.
do $$ begin
  if not exists (select from pg_roles where rolname = 'shorts_app') then
    create role shorts_app nologin;
  end if;
end $$;

-- 🔴 `drop schema public cascade; create schema public`(store.reset · 테스트)로 다시 만든 스키마에는 기본 권한이
--    없다(로컬 DB 의 ACL 이 비어 있었다). usage 가 없으면 앱 역할은 테이블 이름조차 못 찾는다.
grant usage on schema public to shorts_app;
grant select, insert, update, delete on all tables in schema public to shorts_app;
grant usage, select on all sequences in schema public to shorts_app;
-- 앞으로 생길 테이블 · 시퀀스(다음 마이그레이션)에도 같은 권한이 붙는다.
alter default privileges in schema public grant select, insert, update, delete on tables to shorts_app;
alter default privileges in schema public grant usage, select on sequences to shorts_app;

-- ② 지금 있는 행이 갈 곳 + 컬럼 · 정책.
--    owner 는 3단계에서 운영자가 CLI 로 세운다(결정 17). 그때까지 이 워크스페이스는 "가장 먼저 생긴 것" 으로 찾는다
--    (store.home_workspace) — 2단계에서는 모든 요청이 여기로 들어간다.
create temp table _scoped (name text primary key) on commit drop;
insert into _scoped values
    ('sources'), ('chunks'), ('transcripts'), ('stt_spans'), ('utterances'), ('segments'), ('source_ideas'),
    ('runs'), ('run_candidates'), ('clips'), ('clip_parts'), ('clip_reviews'), ('templates'), ('series'),
    ('questions'), ('question_clusters'), ('question_replies'), ('source_comments'),
    ('youtube_channel'), ('clip_uploads'), ('short_stats'), ('short_stats_daily'),
    ('admin_standards'), ('reaction_summaries'), ('stage_calls'), ('embeddings');

do $$
declare
  home uuid;
  t text;
begin
  insert into workspaces (name) values ('기본 워크스페이스') returning id into home;
  for t in select name from _scoped order by name loop
    execute format('alter table %I add column workspace_id uuid references workspaces (id)', t);
    execute format('update %I set workspace_id = %L', t, home);
    execute format('alter table %I alter column workspace_id set not null', t);
    -- 기본값이 연결의 워크스페이스를 읽는다 — 그래서 INSERT 문 77곳을 고치지 않는다.
    -- `current_setting(…, true)` 는 값이 없으면 null, 비워 둔 값은 '' 이다. 둘 다 null 로 모은다 — null 은 정책의 조건을 통과하지 못하고, 관리 연결이라면 not null 에 걸린다.
    execute format($f$alter table %I alter column workspace_id
        set default nullif(current_setting('app.workspace_id', true), '')::uuid$f$, t);
    execute format('alter table %I enable row level security', t);
    -- using 만 적으면 with check 도 같은 식이 된다 — 남의 워크스페이스로 넣거나 옮기는 것도 거절된다.
    execute format($f$create policy workspace_scope on %I
        using (workspace_id = nullif(current_setting('app.workspace_id', true), '')::uuid)$f$, t);
  end loop;
end $$;

-- ③ 유튜브 채널: 서버에 한 행(id = 1)이던 것을 워크스페이스당 한 행으로.
--    id 컬럼을 지우면 기본 키와 `id = 1` CHECK 가 함께 사라진다.
alter table youtube_channel drop column id;
alter table youtube_channel add primary key (workspace_id);

-- ④ (workspace_id, id) 유일 제약. 두 가지 일을 한다 — 두 칸 외래키(⑥)가 가리킬 자리이고, workspace_id 로 시작하는
--    색인이라 정책의 조건이 색인을 탄다. id 가 없는 셋(short_stats · short_stats_daily · youtube_channel)은 색인만 둔다.
do $$
declare t text;
begin
  for t in select name from _scoped order by name loop
    if exists (select from information_schema.columns
               where table_schema = 'public' and table_name = t and column_name = 'id') then
      execute format('alter table %I add constraint %I unique (workspace_id, id)', t, t || '_workspace_id_id_key');
    elsif t <> 'youtube_channel' then   -- youtube_channel 은 ③의 기본 키가 곧 그 색인이다
      execute format('create index %I on %I (workspace_id)', 'idx_' || t || '_workspace', t);
    end if;
  end loop;
end $$;

-- ⑤ 서버 전체에서 유일하던 것을 워크스페이스 안으로. 그대로 두면 두 팀이 같은 영상을 올리거나 같은 이름의 템플릿을
--    만들 때 "이미 있다" 로 막히고, 그 오류가 남의 워크스페이스에 무엇이 있는지를 알려 준다.
alter table sources   drop constraint sources_fingerprint_key, add unique (workspace_id, fingerprint);
alter table templates drop constraint templates_name_key,      add unique (workspace_id, name);
alter table series    drop constraint series_name_key,         add unique (workspace_id, name);
-- 한 댓글에 살아 있는 답글은 하나(016). 같은 영상을 두 팀이 등록할 수 있으니 이것도 워크스페이스 안에서 센다.
drop index uq_question_replies_parent;
create unique index uq_question_replies_parent on question_replies (workspace_id, parent_comment_id)
    where status <> 'FAILED';
-- 부모 id 로 시작하는 유일 제약(chunks · segments · utterances 의 idx, clip_parts · run_candidates 의 ordinal,
-- 질문 · 댓글의 외부 id)은 그 부모가 이미 워크스페이스에 묶여 있어 그대로 둔다. embeddings 의 (kind, ref_id, model, task_type) 도 정수 id 가
-- 서버 전체에서 유일한 동안은 그대로다.

-- ⑥ 외래키 33개를 (workspace_id, 부모 id) 두 칸짜리로 다시 만든다.
--    🔴 **외래키 검사는 정책을 건너뛴다.** 한 칸짜리로 두면 A 의 연결에서 B 의 부모를 가리키는 행이 들어간다
--    (로컬에서 확인했다). 읽기는 그래도 정책이 막지만 남의 행에 매달린 행이 생기고, 그 부모가 지워질 때 함께 지워진다.
--    삭제 규칙은 그대로 옮긴다. set null 은 **부모 id 칸만** 비운다(`set null (col)`, Postgres 15+) —
--    workspace_id 까지 비우면 not null 에 걸려 부모를 지울 수 없게 된다.
do $$
declare
  r record;
  rule text;
begin
  for r in
    select c.conname, child.relname as child, parent.relname as parent, a.attname as col, pa.attname as parent_col,
           c.confdeltype as on_delete
    from pg_constraint c
    join pg_class child  on child.oid = c.conrelid
    join pg_class parent on parent.oid = c.confrelid
    join pg_attribute a  on a.attrelid = c.conrelid  and a.attnum = c.conkey[1]
    join pg_attribute pa on pa.attrelid = c.confrelid and pa.attnum = c.confkey[1]
    where c.contype = 'f' and c.connamespace = 'public'::regnamespace
      and child.relname in (select name from _scoped) and parent.relname in (select name from _scoped)
    order by child.relname, c.conname
  loop
    -- 이 파일이 아는 꼴만 옮긴다. 모르는 꼴(여러 칸 · id 가 아닌 칸 · 다른 삭제 규칙)이 끼어 있으면 조용히
    -- 넘어가지 않고 멈춘다 — 한 칸짜리로 남은 외래키가 곧 구멍이다.
    if r.parent_col <> 'id' or r.on_delete not in ('c', 'n') then
      raise exception '027: 옮길 줄 모르는 외래키다 — %.% (% → %.%, 삭제 규칙 %)',
        r.child, r.conname, r.col, r.parent, r.parent_col, r.on_delete;
    end if;
    rule := case r.on_delete when 'c' then 'cascade' else format('set null (%I)', r.col) end;
    execute format(
      'alter table %I drop constraint %I, add constraint %I foreign key (workspace_id, %I)'
      ' references %I (workspace_id, id) on delete %s',
      r.child, r.conname, r.conname, r.col, r.parent, rule);
  end loop;
end $$;
