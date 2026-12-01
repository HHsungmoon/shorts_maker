"""비밀번호 해시(`accounts/passwords.py`) — stdlib scrypt.

여기서 틀리면 조용히 뚫린다. 해시가 평문이어도, 아무 비밀번호나 통과해도 화면은 "로그인 됨" 이다.
"""

import unittest
from unittest import mock

from shorts_maker.accounts import passwords

GOOD = "correct-horse-battery"


class HashTest(unittest.TestCase):
    def test_the_right_password_verifies_and_a_wrong_one_does_not(self):
        stored = passwords.make(GOOD)
        self.assertTrue(passwords.verify(stored, GOOD))
        self.assertFalse(passwords.verify(stored, GOOD + "x"))
        self.assertFalse(passwords.verify(stored, ""))

    def test_the_stored_value_does_not_contain_the_password(self):
        stored = passwords.make(GOOD)
        self.assertNotIn(GOOD, stored)
        self.assertTrue(stored.startswith(f"scrypt${passwords.LOG_N}${passwords.R}${passwords.P}$"))

    def test_the_same_password_hashes_differently_each_time(self):
        # 솔트가 없으면 같은 비밀번호를 쓰는 두 계정이 DB 에서 드러난다.
        self.assertNotEqual(passwords.make(GOOD), passwords.make(GOOD))

    def test_a_missing_hash_fails_but_still_does_the_work(self):
        # 🔴 없는 이메일에 바로 False 를 돌려주면 응답이 0.1초 빨라서 가입 여부가 시간으로 드러난다.
        with mock.patch.object(passwords, "_derive", wraps=passwords._derive) as derive:
            self.assertFalse(passwords.verify(None, GOOD))
            self.assertFalse(passwords.verify("", GOOD))
        self.assertEqual(derive.call_count, 2)

    def test_a_broken_row_fails_closed(self):
        good = passwords.make(GOOD)
        for stored in (
            "plain-text-password", GOOD, "scrypt$15$8$3$only-five-parts", "bcrypt$15$8$3$c2FsdA$a2V5",
            "scrypt$x$8$3$c2FsdA$a2V5",
            # 비용이 터무니없는 행 — 계산하지 않고 거절한다(128MB 를 시키지 못한다).
            "scrypt$20$8$3$c2FsdA$a2V5", "scrypt$15$8$3$$",
            good.rsplit("$", 1)[0] + "$",
        ):
            with self.subTest(stored=stored[:24]):
                self.assertFalse(passwords.verify(stored, GOOD))

    def test_an_overlong_attempt_is_cut_off_before_hashing(self):
        stored = passwords.make(GOOD)
        with mock.patch.object(passwords, "_derive") as derive:
            self.assertFalse(passwords.verify(stored, "x" * (passwords.MAX_LENGTH + 1)))
        derive.assert_not_called()

    def test_a_hash_made_with_a_lower_cost_still_verifies(self):
        # 비용을 올린 뒤에도 옛 행으로 로그인이 된다 — 매개변수를 행에 적어 두는 이유다.
        salt = b"0123456789abcdef"
        key = passwords._derive(GOOD, salt, 14, 8, 1)
        stored = f"scrypt$14$8$1${passwords._b64(salt)}${passwords._b64(key)}"
        self.assertTrue(passwords.verify(stored, GOOD))


class RuleTest(unittest.TestCase):
    def test_ten_characters_is_the_floor(self):
        passwords.check_rule("a" * passwords.MIN_LENGTH)
        with self.assertRaises(passwords.WeakPassword):
            passwords.check_rule("a" * (passwords.MIN_LENGTH - 1))

    def test_no_character_classes_are_demanded(self):
        # 대문자 · 숫자 · 기호를 요구하면 사람은 `Password1!` 을 만든다. 길이만 본다.
        for password in ("alllowercaseletters", "한글로만 쓴 긴 비밀번호", "1234567890"):
            with self.subTest(password=password):
                passwords.check_rule(password)

    def test_there_is_a_ceiling(self):
        passwords.check_rule("a" * passwords.MAX_LENGTH)
        with self.assertRaises(passwords.WeakPassword):
            passwords.check_rule("a" * (passwords.MAX_LENGTH + 1))


class MemoryTest(unittest.TestCase):
    def test_at_most_two_run_at_once(self):
        # 🔴 scrypt 는 한 번에 32MB 다. 스레드풀 40개가 한꺼번에 돌리면 1.3GB — STT(3.5~4.0GB)와 한 컨테이너다.
        self.assertEqual(passwords._slots._initial_value, 2)
        self.assertEqual(128 * (1 << passwords.LOG_N) * passwords.R, 32 * 1024 * 1024)
        self.assertGreater(passwords.MAXMEM, 128 * (1 << passwords.LOG_N) * passwords.R)


if __name__ == "__main__":
    unittest.main()
