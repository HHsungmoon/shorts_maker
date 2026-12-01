"""세션 쿠키와 속도 제한 — 로그인의 HTTP 쪽 절반.

누구인가를 정하는 일(계정 · 비밀번호 해시 · 세션 행)은 `accounts/` 가 한다. 여기는 **요청에 붙는 것**만 남았다:

  · 쿠키 — 이름과 속성을 한 곳에서 정한다
  · 실패 잠금 — 틀린 비밀번호 · 틀린 가입 코드를 IP 별로 세고 잠근다
  · 요청 수 제한 — 가입 · 둘러보기처럼 맞고 틀림이 없는 요청을 IP 별로 센다

2026-11-30 까지 이 파일은 "비밀번호 둘 + 역할이 담긴 서명 쿠키" 였다(update_plan D19). 서명 토큰은 서버가 끊을 수
없어서 — 멤버를 내보내도 쿠키가 살아 있는 동안은 들어온다 — 서버 세션으로 바꿨고 서명 코드는 지웠다.
"""

import threading
import time

from fastapi import Response

COOKIE_NAME = "sm_session"


def set_cookie(response: Response, token: str, max_age_sec: int, secure: bool) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=max_age_sec,
        # 🔴 httponly: 쿠키를 JS 에서 못 읽게 한다. XSS 가 나도 세션이 바로 새지는 않는다
        # (admin-web 은 localStorage 였고, 그건 스크립트가 그대로 읽어간다).
        httponly=True,
        # lax: 외부 사이트에서 넘어온 POST 에 쿠키가 실리지 않는다 → CSRF 의 기본 경로가 막힌다.
        # strict 로 올리지 않는 이유: 유튜브 동의 화면에서 돌아오는 콜백이 외부에서 넘어온 GET 이라 쿠키가 실려야 한다.
        samesite="lax",
        secure=secure,
        path="/",
    )


def clear_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


# ---------------------------------------------------------------- 실패 잠금

# 🔴 무차별 대입은 실제 위협이다. 창이 없으면 초당 수천 번 시도로 짧은 비밀번호는 며칠이면 뚫린다.
#
# **실패는 IP 별로 센다**(2026-09-16). 예전에는 프로세스 전역 카운터 하나였고, 1인용 도구라는
# 전제에서는 그 절충이 맞았다. 여럿이 로그인하게 되면서 전제가 바뀌었다 — 전역 카운터면
# **남 다섯 명의 오타가 나를 잠근다**: 다섯 번이면 60초 동안 아무도 못 들어온다.
#
# IP 를 돌려가며 두드리는 공격은 **전역 백스톱**이 받는다 — 창 안 전체 실패가 GLOBAL_MAX_FAILURES
# 를 넘으면 그때는 다 같이 잠근다. 평범한 오타로는 닿지 않는 값이라 사람을 막지 않는다.
#
# 세는 방식: 성공할 때까지 누적하는 대신 **창 안의 실패**만 본다. 하루 종일 드문드문
# 틀린 것이 쌓여 잠기는 일이 없다.
#
# 무엇이 실패인가(2026-11-30): 틀린 로그인과 **틀린 가입 코드**. 가입 코드는 서버에 하나뿐인 값이라 로그인
# 비밀번호보다 두드릴 값어치가 크다.
#
# 상태는 프로세스 메모리에만 있다 — 재기동하면 풀린다. 재기동을 일으킬 수 있는 공격자라면
# 이미 더 큰 문제가 있다.
MAX_FAILURES = 5          # 한 IP 가 창 안에 낼 수 있는 실패
WINDOW_SEC = 60           # 실패를 세는 창. 지나간 실패는 잊는다
LOCKOUT_SEC = 60
GLOBAL_MAX_FAILURES = 50  # 창 안 전체 실패. IP 를 바꿔 가며 두드리는 경우의 백스톱
MAX_TRACKED_IPS = 4096    # 메모리 상한

# 🔴 uvicorn 의 동기 엔드포인트는 스레드풀에서 병렬로 돈다 — 카운터를 락 없이 건드리면
# 동시에 들어온 시도가 서로의 증가를 덮어써 잠금이 늦게 걸린다.
_lock = threading.Lock()
_failures: dict[str, list[float]] = {}  # ip → 최근 실패 시각
_locked_until: dict[str, float] = {}  # ip → 잠금이 풀리는 시각
_global_failures: list[float] = []
_global_locked_until = 0.0


def _prune(now: float) -> None:
    """창을 벗어난 기록을 버린다. 부르는 쪽이 `_lock` 을 쥐고 있어야 한다."""
    global _global_locked_until
    for ip in list(_failures):
        fresh = [t for t in _failures[ip] if now - t < WINDOW_SEC]
        if fresh:
            _failures[ip] = fresh
        else:
            del _failures[ip]
    for ip in list(_locked_until):
        if _locked_until[ip] <= now:
            del _locked_until[ip]
    _global_failures[:] = [t for t in _global_failures if now - t < WINDOW_SEC]
    if _global_locked_until <= now:
        _global_locked_until = 0.0
    # 🔴 무한히 자라는 dict 를 프로세스에 두지 않는다. IP 헤더는 앞단이 덮어써서 위조할 수
    # 없으니 실제로는 방문자 수만큼만 자라지만, 상한 없는 메모리는 그 자체로 버그다.
    if len(_failures) > MAX_TRACKED_IPS:
        _failures.clear()


def locked_for(ip: str) -> int:
    """이 IP 가 지금 잠겨 있으면 남은 초, 아니면 0. 전역 백스톱이 걸렸으면 모두가 잠긴다.

    🔴 잠긴 동안에는 **맞는 비밀번호도** 받지 않는다 — 확인 자체를 하지 않아야 잠금이 뜻이 있다. 그래서 부르는 쪽은
    비밀번호를 보기 **전에** 이걸 먼저 부른다(`server.login`).
    """
    now = time.time()
    with _lock:
        _prune(now)
        until = max(_locked_until.get(ip, 0.0), _global_locked_until)
    remaining = until - now
    return max(0, int(remaining)) if remaining > 0 else 0


def note_failure(ip: str) -> None:
    """틀린 시도 하나. 창 안에 MAX_FAILURES 번이면 그 IP 를 잠근다."""
    global _global_locked_until
    now = time.time()
    with _lock:
        _prune(now)
        _failures.setdefault(ip, []).append(now)
        _global_failures.append(now)
        if len(_failures[ip]) >= MAX_FAILURES:
            _locked_until[ip] = now + LOCKOUT_SEC
            _failures.pop(ip, None)
        if len(_global_failures) >= GLOBAL_MAX_FAILURES:
            _global_locked_until = now + LOCKOUT_SEC
            _global_failures.clear()


def note_success(ip: str) -> None:
    """맞았다. 그 IP 의 실패 기록을 지운다 — 네 번 틀리고 맞힌 사람이 다음 오타 하나에 잠기지 않는다."""
    with _lock:
        _failures.pop(ip, None)
        _locked_until.pop(ip, None)


# ---------------------------------------------------------------- 요청 수 제한

class Limiter:
    """IP 하나가 창 안에 보낼 수 있는 요청 수. 맞고 틀림이 없는 요청에 쓴다 — 가입(계정이 생긴다) · 둘러보기(세션이 생긴다).

    2026-11-30 까지 시청자 질문에 쓰던 것(`answers/viewers.check_rate`)과 같은 방식이다: 메모리에 최근 요청 시각을
    두고 창으로 센다. 그쪽은 시청자 쪽과 함께 걷어냈고 계정 쪽에 새로 둔다.
    """

    def __init__(self, limit: int, window_sec: int) -> None:
        self.limit, self.window_sec = limit, window_sec
        self._lock = threading.Lock()
        self._seen: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        """받아도 되면 그 요청을 세고 True. 넘쳤으면 세지 않고 False — 막힌 요청이 창을 늘리지 않는다."""
        now = time.time()
        with self._lock:
            recent = [t for t in self._seen.get(key, []) if now - t < self.window_sec]
            if len(recent) >= self.limit:
                self._seen[key] = recent
                return False
            recent.append(now)
            self._seen[key] = recent
            if len(self._seen) > MAX_TRACKED_IPS:
                self._seen.clear()
            return True

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()


# 가입: 한 사람이 1분에 몇 번씩 가입할 일이 없다. 오타로 되돌아온 것까지 넉넉히 받는 값이다.
signups = Limiter(limit=10, window_sec=60)
# 둘러보기: 누를 때마다 세션 행이 하나 생긴다. 같은 공유기 뒤의 여럿(행사장)이 함께 눌러도 닿지 않을 값으로 잡았다.
guests = Limiter(limit=30, window_sec=60)


def reset_throttle() -> None:
    """테스트 전용 — 모듈 전역 상태가 테스트 간에 새지 않게 한다."""
    global _global_locked_until
    with _lock:
        _failures.clear()
        _locked_until.clear()
        _global_failures.clear()
        _global_locked_until = 0.0
    signups.reset()
    guests.reset()
