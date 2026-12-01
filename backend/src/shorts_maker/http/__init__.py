"""HTTP 층 — FastAPI 앱 조립과 라우터. 도메인 로직은 없다.

server.py           앱 조립 · 공개 라우트(/auth/** · /health · /debug · SPA catch-all) · serve()
deps.py             cfg · 잡 큐 · 인증 의존성(require_user · require_member · require_owner) · client_ip · DB 접속
account.py          /api/me/** · /api/youtube/callback — 로그인한 사람(계정 라우터)
studio.py           /api/w/{workspace_id}/** — 그 워크스페이스의 멤버(워크스페이스 라우터)
workspace_admin.py  /api/w/{workspace_id}/admin/** — owner(관리 라우터, studio 의 하위)
youtube.py          유튜브 — 하위 라우터 셋(멤버 · owner · 계정)
layouts.py          숏폼 편집 — studio 의 하위 라우터
auth.py             세션 쿠키 · 실패 잠금 · 요청 수 제한. 계정과 세션 행은 accounts/ 가 한다
debug_page.py       node 빌드 없이 보는 개발용 단일 페이지
"""
