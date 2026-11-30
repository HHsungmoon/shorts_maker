"""시청자 질문 → 답 클립 (docs/tease.md, update_plan.md §3). 제품명(CLIPQ)은 코드에 안 쓴다.

M2 부터 채워진다: embeddings(임베딩 저장·코사인) · clusters([집계] · 상태 기계 transition()) ·
routing(검색/rank 분기) · retrieval · judge. 기존 pipeline 을 부르되 거꾸로는 안 된다.
질문의 출처는 livechat(라이브 채팅 다시보기) · comments(유튜브 댓글) 둘이다 — 우리 시청자 페이지와 그 모듈
(viewers · events · suggest)은 2026-11-30 에 걷어냈다(update_plan D17).
"""
