-- 025 — 시청자 쪽을 걷어낸다 (update_plan D17, 2026-11-30)
--
-- 모방 유튜브(`/watch`)와 공개 API(`/api/watch/**`)를 코드에서 지웠다. 질문은 유튜브 댓글 · 라이브 채팅에서 오고
-- 숏폼은 유튜브 업로드로 나간다. 이 파일은 그 면이 DB 에 남긴 것을 지운다 — 회원가입과 워크스페이스 격리(026 · 027)를
-- 붙이기 **전에** 치운다. 남겨 두면 "누구의 것인가" 를 물을 수 없는 테이블과 컬럼에 격리 규칙의 예외가 하나씩 붙는다.
--
-- 🔴 되돌릴 수 없다. 돌리기 전에 덤프를 뜬다(로컬 · 운영 모두).
--    로컬 실측(2026-11-30): question_likes 0행 · viewer_events 16행 · 발행 영상 5/5 · 발행 클립 3/10 ·
--    PUBLISHED 클러스터 3 · 임베딩 kind='clip' 4행.

-- ① 좋아요와 퍼널. 둘 다 익명 쿠키 시청자만 쓰던 테이블이다. 인덱스 · 외래키는 테이블과 함께 사라진다.
drop table viewer_events;
drop table question_likes;

-- ② 우리 페이지 발행. `sources.published` 는 /watch 목록 노출, `clips.published_at` 은 시청자에게 클립 공개였다.
--    유튜브에 올렸는지는 `clip_uploads` 가 말한다 — 이 두 컬럼과 무관하다.
--    (`source_comments.published_at` 은 유튜브 댓글이 쓰인 시각이라 다른 것이다. 남는다.)
alter table sources drop column published;
alter table clips   drop column published_at;

-- ③ 클러스터 상태 PUBLISHED. "published_at 이 찬 클립이 정확히 하나" 라는 뜻이었으니 ②와 함께 뜻을 잃는다.
--    만든 숏폼이 있는 상태는 REVIEW 다 — 남은 행을 그리로 옮긴 뒤 CHECK 에서 뺀다.
--    🔴 순서가 중요하다: 먼저 옮기지 않으면 새 CHECK 가 그 행에서 걸린다.
update question_clusters set status = 'REVIEW' where status = 'PUBLISHED';
alter table question_clusters drop constraint question_clusters_status_check;
alter table question_clusters add constraint question_clusters_status_check
    check (status in ('OPEN', 'IN_PROGRESS', 'REVIEW', 'DECLINED', 'UNANSWERABLE'));

-- ④ 임베딩 kind 'clip' (008). 질문을 남긴 시청자에게 발행 숏폼을 추천하려고 클립 대사를 임베딩해 둔 것이다
--    (answers/suggest.py — 지웠다). 읽는 곳이 없어졌으니 행도, kind 도 닫는다.
delete from embeddings where kind = 'clip';
alter table embeddings drop constraint embeddings_kind_check;
alter table embeddings add constraint embeddings_kind_check
    check (kind in ('segment', 'question', 'cluster'));

-- 남기는 것 — 일부러 손대지 않는다.
--   · `questions.origin = 'page'` 행과 그 CHECK. 우리 페이지에서 받은 질문은 이미 묶음의 일부다. 새로 생기지 않을 뿐이다.
--     기본값 'page' 도 그대로 둔다 — CLI 의 평가 세트(`sm answers eval-cluster`) · 리허설 시드가 출처 없이 질문을 넣는다.
--   · `questions.viewer_id`. 댓글 · 채팅 작성자의 채널 id 해시가 들어가 같은 사람의 질문을 한 사람으로 센다.
