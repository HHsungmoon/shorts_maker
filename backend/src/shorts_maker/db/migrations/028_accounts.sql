-- 028 — 계정: users · memberships · sessions · invites · password_resets (update_plan D19, 2026-11-30)
--
-- 2단계(026 · 027)는 워크스페이스와 격리만 만들고 "누구인가" 는 비워 두었다. 여기서 사람이 생긴다.
--
--   users ──< memberships >── workspaces      한 사람이 여러 곳에, 한 곳에 여러 사람. 역할은 소속마다 따로다
--   users ──< sessions                        쿠키 토큰의 sha256 · 만료
--   workspaces ──< invites                    초대 링크 토큰의 sha256 · 역할 · 만료
--   users ──< password_resets                 재설정 링크 토큰의 sha256 · 만료 · 썼는지
--
-- 🔴 이 테이블들은 **워크스페이스 밖**에 있다(db/store.py ACCOUNT_TABLES). workspace_id 정책이 없다 — 로그인은 워크스페이스를
--    고르기 전에 일어나고, 초대 수락은 아직 멤버가 아닌 사람이 한다. 대신 이 테이블들의 SQL 은 `accounts/` 안에만 둔다
--    (tests/accounts/test_boundary.py 가 지킨다). 앱 역할(shorts_app)의 권한은 027 의 default privileges 가 붙인다.
-- 🔴 id 는 uuid7 이다(결정 11 — 새 테이블만). 주소와 응답에 실리는 값이라 정수면 "몇 번째 가입자인가" 가 보인다.
--    토큰은 uuid 로 만들지 않는다 — uuid7 에는 만든 시각이 들어 있다. 토큰은 무작위 256비트이고 DB 에는 해시만 남긴다.

-- ============================================================
-- users — 계정
-- ============================================================
create table users (
    id            uuid primary key default uuidv7(),
    -- 🔴 **소문자로** 저장한다. 대소문자만 다른 주소로 두 번 가입하지 못한다. 넣기 전에 코드가 내린다(accounts/users.py) —
    --    여기 CHECK 는 그걸 빠뜨린 경로를 막는다. 이메일 주인인지는 확인하지 않는다(메일을 보내지 않는다, 결정 1 · 4).
    -- 둘러보기 계정만 비어 있다 — 받는 사람이 없는 계정에 가짜 주소를 지어 넣지 않는다.
    email         text check (email = lower(email) and length(email) between 3 and 254),
    name          text not null check (length(trim(name)) between 1 and 60),
    -- `scrypt$<log2 N>$<r>$<p>$<salt>$<key>`. 매개변수가 값에 들어 있어 나중에 올릴 수 있다(accounts/passwords.py).
    -- null = 비밀번호로는 못 들어오는 계정(둘러보기 · 뒤에 붙일 Google 로그인). 🔴 어떤 응답에도 싣지 않는다.
    password_hash text,
    -- 둘러보기 계정(결정 15). 로그인 화면의 [둘러보기] 가 이 계정의 세션을 만든다. 모든 라우터에서 읽기만 통과한다.
    guest         boolean not null default false,
    -- 정지. 세션 조회가 이 값을 함께 보므로 다음 요청부터 막힌다(`sm user disable`).
    disabled_at   timestamptz,
    created_at    timestamptz not null default now(),
    check (guest or email is not null),
    -- 둘러보기 계정은 비밀번호가 없다. 있으면 "누구나 들어오는 계정" 에 주인이 생긴다.
    check (not guest or password_hash is null)
);
create unique index users_email_key on users (email);
-- 🔴 둘러보기 계정은 서버에 **하나**다. 둘이면 [둘러보기] 가 어느 쪽으로 들어가는지가 정해지지 않는다.
create unique index users_guest_key on users (guest) where guest;

-- 워크스페이스를 만든 사람. 한 사람이 만들 수 있는 개수(3)를 세는 데 쓴다 — 소속(owner)과는 다른 질문이다.
-- 027 이 만든 "기본 워크스페이스" 는 null 이다(만든 사람이 없다).
alter table workspaces add column created_by uuid references users (id) on delete set null;
create index idx_workspaces_created_by on workspaces (created_by);

-- ============================================================
-- memberships — 소속과 역할
-- ============================================================
create table memberships (
    workspace_id uuid not null references workspaces (id) on delete cascade,
    user_id      uuid not null references users (id) on delete cascade,
    -- owner  : 전부 + 멤버 · 초대 · 유튜브 채널 연결 · 이름
    -- editor : 영상 작업 전부
    -- viewer : 읽기만(HTTP 메서드로 가른다 — http/deps.SAFE_METHODS)
    -- 🔴 워크스페이스에는 owner 가 한 명 이상 있어야 한다. 여러 행에 걸친 조건이라 CHECK 로 못 지킨다 —
    --    accounts/workspaces.py 가 같은 트랜잭션에서 owner 행을 잠그고 센다.
    role         text not null check (role in ('owner', 'editor', 'viewer')),
    created_at   timestamptz not null default now(),
    primary key (workspace_id, user_id)
);
-- "내가 속한 워크스페이스" — 로그인할 때마다 읽는다.
create index idx_memberships_user on memberships (user_id);

-- ============================================================
-- sessions — 로그인한 상태
-- ============================================================
create table sessions (
    id           uuid primary key default uuidv7(),
    user_id      uuid not null references users (id) on delete cascade,
    -- 🔴 sha256(쿠키 토큰). 원문은 저장하지 않는다 — DB 가 새도 그 값으로는 로그인하지 못한다.
    token_hash   bytea not null unique,
    created_at   timestamptz not null default now(),
    -- 요청마다 쓰지 않는다. 5분에 한 번만 갱신하고 그때 만료도 민다(accounts/sessions.py).
    last_seen_at timestamptz not null default now(),
    expires_at   timestamptz not null
);
create index idx_sessions_user on sessions (user_id);

-- ============================================================
-- invites — 초대 링크
-- ============================================================
create table invites (
    id           uuid primary key default uuidv7(),
    workspace_id uuid not null references workspaces (id) on delete cascade,
    token_hash   bytea not null unique,
    -- 🔴 owner 는 초대로 줄 수 없다. 링크는 받은 사람이 누구든 통과하므로, 들어온 뒤에 사람을 보고 올린다.
    role         text not null check (role in ('editor', 'viewer')),
    created_by   uuid references users (id) on delete set null,
    expires_at   timestamptz not null,
    max_uses     integer not null default 1 check (max_uses >= 1),
    used_count   integer not null default 0 check (used_count >= 0),
    revoked_at   timestamptz,
    created_at   timestamptz not null default now(),
    check (used_count <= max_uses)
);
create index idx_invites_workspace on invites (workspace_id);

-- ============================================================
-- password_resets — 비밀번호 재설정 링크
-- ============================================================
-- 운영자가 `sm user reset-link <email>` 로 만들어 당사자에게 전한다(결정 4 — 메일 발송 없이 시작한다).
create table password_resets (
    id          uuid primary key default uuidv7(),
    user_id     uuid not null references users (id) on delete cascade,
    token_hash  bytea not null unique,
    expires_at  timestamptz not null,
    used_at     timestamptz,
    created_at  timestamptz not null default now()
);
create index idx_password_resets_user on password_resets (user_id);

-- ============================================================
-- stage_calls.user_id — 누가 했는지
-- ============================================================
-- 기록은 이 한 곳에만 남긴다(영상 · 클립마다 만든 사람을 적지 않는다). 워크스페이스와 같은 길로 채운다 — 연결에 넣은
-- 값(`app.user_id`, db/store.py)을 기본값이 읽는다. 그래서 stage_calls 를 쓰는 INSERT 를 한 줄도 고치지 않는다.
-- CLI 와 옛 행은 null 이다. 🔴 컬럼을 먼저 만들고 기본값을 붙인다 — 한 문장으로 하면 기본값이 지금 있는 행에도 계산된다.
alter table stage_calls add column user_id uuid references users (id) on delete set null;
alter table stage_calls alter column user_id set default nullif(current_setting('app.user_id', true), '')::uuid;
