-- 026 — 워크스페이스 (회원가입 · 팀 워크스페이스 2단계, update_plan D18, 2026-11-30)
--
-- 팀 하나가 영상 · 클립 · 질문을 공유하는 단위다. 이 파일은 그 테이블 하나만 만든다 — 계정 쪽(users · memberships ·
-- sessions · invites)은 로그인 방식 결정(설계 결정 1 · 2 · 4~7 · 9)이 끝난 뒤 3단계의 새 번호로 덧붙인다.
-- 격리(027)가 필요로 하는 것은 "어느 워크스페이스의 행인가" 뿐이라 여기까지만 먼저 깐다.
--
-- 🔴 id 는 uuid7 이다(결정 11 — 새 테이블만. 기존 테이블의 정수 id 는 그대로다). 주소(`/studio/w/<id>/…`)에 나가는
--    값이라 추측할 수 없어야 하고, 시간순으로 정렬되는 편이 색인에 좋다.
-- 🔴 `uuidv7()` 은 **Postgres 18** 내장이다(결정 12). 17 에서는 이 파일이 "function uuidv7() does not exist" 로
--    멈춘다 — compose 의 db 이미지를 18 로 올린 뒤에 돈다.

create table workspaces (
    id          uuid primary key default uuidv7(),
    -- 화면 위 막대의 전환기에 보이는 이름. 60자는 그 칸이 한 줄에 담는 길이다.
    name        text not null check (length(trim(name)) between 1 and 60),
    created_at  timestamptz not null default now()
    -- created_by(만든 사람)는 users 가 생기는 3단계 마이그레이션이 붙인다.
);
