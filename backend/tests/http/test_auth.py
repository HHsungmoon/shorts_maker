"""로그인의 HTTP 쪽 절반 — 실패 잠금 · 요청 수 제한 · 쿠키 속성(`http/auth.py`).

여기서 틀리면 조용히 뚫린다. 잠금이 안 걸려도 화면상으로는 똑같이 "비밀번호가 틀렸습니다" 라 눈으로는 알 수 없다.

2026-11-30 까지 이 파일은 서명 쿠키(`issue` · `verify` · 역할이 담긴 토큰)도 봤다. 서버 세션으로 바꾸며 그 코드와
테스트를 함께 지웠다 — 세션은 `tests/accounts/test_sessions.py`, 비밀번호는 `tests/accounts/test_passwords.py` 가 본다.
"""

import time
import unittest
from unittest import mock

from fastapi import Response

from shorts_maker.http import auth

# 잠금이 IP 별이라 테스트도 주소를 준다(2026-09-16). 서버는 앞단이 덮어쓰는 헤더 하나에서 읽는다(deps.client_ip).
IP = "203.0.113.7"


def fail(ip: str = IP, times: int = 1) -> None:
    for _ in range(times):
        auth.note_failure(ip)


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        auth.reset_throttle()

    tearDown = setUp

    def test_nothing_is_locked_at_first(self):
        self.assertEqual(auth.locked_for(IP), 0)

    def test_locks_out_after_repeated_failures(self):
        fail(times=auth.MAX_FAILURES - 1)
        self.assertEqual(auth.locked_for(IP), 0)
        fail()
        self.assertGreater(auth.locked_for(IP), 0)

    def test_a_success_clears_the_failure_count(self):
        # 하루 종일 오타를 냈다고 해서 그 뒤의 정상 사용이 잠기면 안 된다.
        fail(times=auth.MAX_FAILURES - 1)
        auth.note_success(IP)
        fail(times=auth.MAX_FAILURES - 1)
        self.assertEqual(auth.locked_for(IP), 0)

    def test_the_lockout_expires(self):
        fail(times=auth.MAX_FAILURES)
        with mock.patch.object(auth.time, "time", return_value=time.time() + auth.LOCKOUT_SEC + 1):
            self.assertEqual(auth.locked_for(IP), 0)


class PerAddressThrottleTest(unittest.TestCase):
    """🔴 잠금은 **IP 별**이다 (2026-09-16).

    서로 모르는 여럿이 같은 문으로 들어온다. 카운터가 전역이면 남의 오타 다섯 번이 나를 잠근다.
    IP 를 돌려가며 두드리는 쪽은 전역 백스톱이 받는다.
    """

    def setUp(self):
        auth.reset_throttle()

    tearDown = setUp

    def test_one_address_locking_does_not_lock_another(self):
        fail("10.0.0.1", auth.MAX_FAILURES)
        self.assertGreater(auth.locked_for("10.0.0.1"), 0)
        self.assertEqual(auth.locked_for("10.0.0.2"), 0)

    def test_failures_outside_the_window_are_forgotten(self):
        """창을 벗어난 실패는 잊는다 — 드문드문 틀린 게 쌓여 잠기면 안 된다."""
        fail(times=auth.MAX_FAILURES - 1)
        later = time.time() + auth.WINDOW_SEC + 1
        with mock.patch.object(auth.time, "time", return_value=later):
            fail()
            # 옛 실패가 살아 있었다면 이 한 번으로 잠겼을 것이다.
            self.assertEqual(auth.locked_for(IP), 0)

    def test_many_addresses_together_still_trip_the_global_backstop(self):
        """IP 를 바꿔 가며 두드리는 경우. 한 IP 당 한도 밑이라도 전체가 넘으면 잠근다."""
        for n in range(auth.GLOBAL_MAX_FAILURES):
            fail(f"10.1.{n // 256}.{n % 256}")
        # 아직 한 번도 틀리지 않은 주소까지 잠긴다 — 그게 백스톱의 뜻이다.
        self.assertGreater(auth.locked_for("192.168.0.9"), 0)

    def test_the_backstop_is_far_above_ordinary_typos(self):
        # 사람이 오타로 닿는 값이면 백스톱이 곧 전역 잠금이 된다. 한 IP 한도의 몇 배여야 한다.
        self.assertGreaterEqual(auth.GLOBAL_MAX_FAILURES, auth.MAX_FAILURES * 5)

    def test_a_success_elsewhere_does_not_unlock_a_locked_address(self):
        fail("10.0.0.1", auth.MAX_FAILURES)
        auth.note_success("10.0.0.2")
        self.assertGreater(auth.locked_for("10.0.0.1"), 0)


class LimiterTest(unittest.TestCase):
    """가입 · 둘러보기처럼 맞고 틀림이 없는 요청의 IP 별 상한."""

    def test_allows_up_to_the_limit_then_refuses(self):
        limiter = auth.Limiter(limit=3, window_sec=60)
        self.assertEqual([limiter.allow(IP) for _ in range(4)], [True, True, True, False])

    def test_each_address_has_its_own_count(self):
        limiter = auth.Limiter(limit=1, window_sec=60)
        self.assertTrue(limiter.allow("10.0.0.1"))
        self.assertTrue(limiter.allow("10.0.0.2"))
        self.assertFalse(limiter.allow("10.0.0.1"))

    def test_the_window_slides(self):
        limiter = auth.Limiter(limit=1, window_sec=60)
        self.assertTrue(limiter.allow(IP))
        with mock.patch.object(auth.time, "time", return_value=time.time() + 61):
            self.assertTrue(limiter.allow(IP))

    def test_refused_requests_do_not_extend_the_window(self):
        # 막힌 요청까지 세면 계속 두드리는 쪽은 영영 못 들어온다 — 창이 끝나면 풀려야 한다.
        limiter = auth.Limiter(limit=1, window_sec=60)
        start = time.time()
        self.assertTrue(limiter.allow(IP))
        with mock.patch.object(auth.time, "time", return_value=start + 30):
            self.assertFalse(limiter.allow(IP))
        with mock.patch.object(auth.time, "time", return_value=start + 61):
            self.assertTrue(limiter.allow(IP))

    def test_reset_throttle_clears_the_shared_limiters(self):
        for _ in range(auth.signups.limit):
            auth.signups.allow(IP)
        self.assertFalse(auth.signups.allow(IP))
        auth.reset_throttle()
        self.assertTrue(auth.signups.allow(IP))
        auth.reset_throttle()


class CookieTest(unittest.TestCase):
    def header(self, secure: bool) -> str:
        response = Response()
        auth.set_cookie(response, "token-value", 3600, secure)
        return response.headers["set-cookie"]

    def test_the_cookie_is_not_readable_by_scripts(self):
        header = self.header(secure=True)
        self.assertIn(f"{auth.COOKIE_NAME}=token-value", header)
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)
        self.assertIn("Secure", header)
        self.assertIn("Path=/", header)

    def test_secure_is_left_off_only_when_asked(self):
        # 로컬(http)에서는 Secure 쿠키가 실리지 않는다 — 설정이 끈다(config.cookie_secure).
        self.assertNotIn("Secure", self.header(secure=False))


if __name__ == "__main__":
    unittest.main()
