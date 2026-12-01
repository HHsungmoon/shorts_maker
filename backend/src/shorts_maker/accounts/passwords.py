"""비밀번호 해시와 규칙. stdlib `hashlib.scrypt` 하나로 끝낸다(결정 1).

라이브러리(argon2-cffi · bcrypt)를 들이지 않는 이유: scrypt 는 표준 라이브러리에 있고 OWASP 가 권하는 셋 중 하나다.
런타임 동작이 달라지는 근거가 없으면 의존성을 늘리지 않는다(CLAUDE.md Workflow).

저장 형식: `scrypt$<log2 N>$<r>$<p>$<salt>$<key>`. 🔴 매개변수가 값에 들어 있다 — 나중에 비용을 올려도 옛 해시는
자기 매개변수로 확인되고, 그 사람이 다음에 로그인할 때 새 값으로 다시 만들 수 있다(TODO: 다시 만들기는 아직 없다).
"""

import base64
import hashlib
import hmac
import secrets
import threading

# 비용. OWASP 가 `N=2^17 · r=8 · p=1` 과 같은 강도로 적는 조합이다.
# 🔴 2^17 을 고르지 않은 이유는 메모리다. scrypt 는 128 · N · r 바이트를 쓴다 — 2^17 이면 128MB, 2^15 면 32MB.
#    이 컨테이너는 상한 5g 안에서 STT 가 3.5~4.0GB 를 쓴다(CLAUDE.md Stack). 로그인 몇 건이 겹쳐 STT 를 죽이면 안 된다.
# 실측(2026-11-30, M 시리즈 맥 · Python 3.12): 한 번에 112~127ms.
LOG_N = 15
R = 8
P = 3
SALT_BYTES = 16
KEY_BYTES = 32
# 🔴 `hashlib.scrypt` 의 기본 메모리 한도(32MiB)에 딱 걸린다. 넘기지 않으면 "memory limit exceeded" 로 죽는다(실측).
MAXMEM = 64 * 1024 * 1024

# 🔴 **동시에 둘까지만** 계산한다. 로그인은 없는 이메일에도 해시를 돌리므로(응답 시간으로 가입 여부가 갈리지 않게),
# 한 사람이 요청 40개를 한꺼번에 보내면 스레드풀(기본 40)이 전부 32MB 씩 잡아 1.3GB 가 된다 — IP 잠금은 첫 실패가
# 기록된 **뒤에** 걸려서 그 한 번의 몰아치기는 못 막는다. 둘로 묶으면 계정 쪽이 쓰는 메모리는 64MB 를 넘지 않는다.
# 기다리는 쪽은 줄을 설 뿐이다(한 건 0.1초).
_slots = threading.BoundedSemaphore(2)

MIN_LENGTH = 10
# 상한은 규칙이 아니라 보호다 — 수 MB 짜리 "비밀번호" 를 해시에 넣게 두지 않는다.
MAX_LENGTH = 256


class WeakPassword(ValueError):
    """규칙에 못 미친다. 메시지를 그대로 보인다."""


def check_rule(password: str) -> None:
    """🔴 길이만 본다(결정 — 10자 이상). 글자 종류를 강제하지 않는다: 대문자 · 숫자 · 기호를 요구하면 사람은
    `Password1!` 을 만든다. 길이가 더 값싸게 강도를 올린다."""
    if len(password) < MIN_LENGTH:
        raise WeakPassword(f"비밀번호는 {MIN_LENGTH}자 이상이어야 합니다")
    if len(password) > MAX_LENGTH:
        raise WeakPassword(f"비밀번호는 {MAX_LENGTH}자 이하여야 합니다")


def _derive(password: str, salt: bytes, log_n: int, r: int, p: int) -> bytes:
    with _slots:
        return hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=1 << log_n, r=r, p=p, maxmem=MAXMEM, dklen=KEY_BYTES,
        )


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make(password: str) -> str:
    """저장할 해시. 규칙 검사는 부르는 쪽이 먼저 한다(`check_rule`) — 여기는 만들기만 한다."""
    salt = secrets.token_bytes(SALT_BYTES)
    return f"scrypt${LOG_N}${R}${P}${_b64(salt)}${_b64(_derive(password, salt, LOG_N, R, P))}"


# 없는 계정 · 비밀번호 없는 계정에 대고 돌릴 가짜. 값은 아무래도 좋다 — 계산에 걸리는 시간만 필요하다.
_DUMMY_SALT = b"\x00" * SALT_BYTES


def verify(stored: str | None, attempt: str) -> bool:
    """이 비밀번호가 맞는가.

    🔴 `stored` 가 없어도(없는 이메일 · 둘러보기 계정) **같은 계산을 한 번 한다.** 바로 False 를 돌려주면 응답이
    0.1초 빨라서 그 이메일이 가입돼 있는지가 시간으로 드러난다.
    🔴 비교는 `hmac.compare_digest` — `==` 는 일치하는 앞부분 길이만큼 시간이 달라진다.
    """
    if len(attempt) > MAX_LENGTH:
        # 규칙을 통과한 비밀번호는 이 길이를 넘지 않는다. 해시에 넣지 않고 끊는다.
        return False
    parsed = _parse(stored) if stored else None
    if parsed is None:
        _derive(attempt, _DUMMY_SALT, LOG_N, R, P)
        return False
    log_n, r, p, salt, key = parsed
    return hmac.compare_digest(_derive(attempt, salt, log_n, r, p), key)


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        log_n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, key = _unb64(parts[4]), _unb64(parts[5])
    except ValueError:
        return None
    # 값은 우리 DB 에서만 오지만, 망가진 행 하나가 128MB 계산을 시키게 두지 않는다(MAXMEM 이 어차피 거절한다).
    if not (10 <= log_n <= LOG_N and 1 <= r <= R and 1 <= p <= 16) or not salt or not key:
        return None
    return log_n, r, p, salt, key
