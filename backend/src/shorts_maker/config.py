"""환경설정 로딩. 의존성을 늘리지 않으려고 .env 파서를 직접 둔다(10줄이면 끝난다)."""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# 이 파일 기준 `backend/` 를 가리킨다. 상대 경로로 적힌 설정(.env·work·sources)은 전부
# 이 아래로 풀린다 — 레포 루트가 아니다. web/ 은 이 경로와 무관하다.
BACKEND_ROOT = Path(__file__).resolve().parents[2]

DEFAULTS = {
    # DB 커넥션 풀의 최대 연결 수. 컨테이너는 compose 에서 20을 받고(2026-09-16), 이 기본값 8은
    # 호스트 CLI·테스트용이다 — 둘 다 프로세스 하나에서 순차로 일해 더 필요하지 않다.
    # 🔴 올릴 때 보는 값은 연결 수가 아니라 autovacuum·work_mem 이다(db/store.py 주석의 실측).
    "SHORTS_DB_POOL_MAX": "8",
    "SHORTS_GEMINI_MODEL": "gemini-3.6-flash",
    # 🔴 small → large-v3 (2026-10-24). 한국어 입시설명회 세 구간(5분)을 나란히 돌린 실측:
    #   small 은 받침·조사를 계속 흘렸다(산발→선발, 서광대, 7인회, 20년→20명, 자란 거→잘한 거).
    #   large-v3 는 그게 거의 없었다. 대신 실시간보다 느리고(2스레드 0.7x) 피크가 3.5~4.0GB 다.
    # 8/29 에 small 을 고른 근거(make_shorts §7)는 철학 강연 5분의 고유명사 몇 개였다 — 일반 단어는
    # 재지 않았다. 고유명사·도메인 용어는 모델을 키워도 남는다("수능최저"→"수능체제") — 그건 원본별
    # 교정 사전(sources.stt_fixes)이 맡는다.
    # 🔴 컨테이너 상한(compose mem_limit)과 묶인 값이다. small 로 되돌리면 상한도 같이 내려도 된다.
    "SHORTS_WHISPER_MODEL": "large-v3",
    # 임베딩. 🔴 dim 을 바꾸면 저장된 벡터와 섞이면 안 된다 — embeddings 테이블이 (model, dim, task_type)
    # 을 함께 저장하고 다른 조합은 무시한다. 768 을 쓰는 이유는 3072 대비 저장이 1/4 이고, 짧은 한국어
    # 질문끼리의 유사도 순위는 거의 같기 때문이다(θ 는 dim 에 따라 다시 튜닝해야 한다).
    "SHORTS_EMBED_MODEL": "gemini-embedding-001",
    "SHORTS_EMBED_DIM": "768",
    # 질문을 기존 대표 문장에 붙일 코사인 임계값. 넘지 못하면 단독 클러스터가 된다.
    # `sm answers eval-cluster` 로 튜닝한다 — tease §13 의 "0.85 시작".
    "SHORTS_CLUSTER_THETA": "0.85",
    # 답 클립의 길이 예산(초). 🔴 프롬프트에 알려주고 **코드가 강제한다** — LLM 이 말한 길이는 믿지 않는다.
    #
    # 🔴 30 → 40 으로 올렸다(2026-10-13). **조합 후보가 이 값 때문에 조용히 망가지고 있었다.**
    # 실측: "교과전형과 논술전형의 수능 최저 등급은 각각 어떻게 되나요?" 로 답하기를 돌렸을 때
    #   30초: 조각 2 가 50:10 부터 시작 → judge `answers=false` 40점
    #   40초: 조각 2 가 50:06 부터 시작 → judge `answers=true`  95점 (추천)
    # 잘려 나간 4초가 **"이 논술 전형 선발할 때"** 였다. 그 말이 없으면 두 번째 조각이 어느 전형
    # 얘기인지 알 수 없어 비교가 성립하지 않는다. 판정은 처음부터 맞았고 입력이 모자랐던 것이다.
    #
    # 조각마다 "무엇에 대한 답인지" 를 세우는 한 문장이 필요해서 **조합은 단일 컷보다 구조적으로
    # 더 든다.** 예산이 한 덩어리 기준으로 잡혀 있으면 조각이 늘수록 각 조각이 맥락을 잃는다.
    # 30초는 단일 컷에 맞춘 값이었다. 숏폼 길이로도 40초는 여전히 짧은 쪽이다.
    #
    # 🔴 40 → 60 으로 올렸다(2026-10-31). 같은 이유가 Jev 엔진에서 다시 나왔다 — 서강대 "취업률 및 계열별
    # 취업 현황" 에서 "취업률 1등" 35초 + "인문계열도 똑같이 높은 취업률" 20초 = 55초라 조합이 지어지지
    # 않아 질문의 뒤 절반이 빠졌다. 60초는 쇼츠 상한이기도 하다.
    "SHORTS_TEASER_MAX_SEC": "60",
    # 🔴 청크 하나의 최대 길이(초). **메모리 상한이지 취향이 아니다** — whisper 는 전사 길이에 비례해
    # 메모리를 쓴다. 실측(2026-09-06): 30분 청크가 1.4GB, 95분을 한 번에 돌리자 컨테이너 한도
    # 2.93GB 를 넘겨 OOM 으로 죽었다. 기본 30분(1800초)이면 small 기준 1.4GB 안쪽이다.
    # TODO: large-v3 로 바꾼 뒤(2026-10-24) 30분 조각의 피크는 아직 안 쟀다 — 5분 구간이 3.5~4.0GB 였다.
    # 사용자는 분석할 범위만 고르고, 그 안을 몇 조각으로 나눌지는 코드가 정한다.
    "SHORTS_CHUNK_MAX_SEC": "1800",
    # 질문으로 구간을 검색할 때 가져올 후보 수와, "이 영상엔 답이 없다" 로 볼 최소 유사도.
    # 🔴 프롬프트와 원본 응답을 stage_calls 에 남기는가. 판정이 이상할 때 **모델이 무엇을 보고
    # 무엇을 답했는지**를 화면에서 확인하는 유일한 길이다(마이그레이션 005). 끄면 그 확인을
    # 하려고 같은 호출을 다시 해야 하고, 무료 등급에서는 그 재현이 할당량을 깎는다.
    # 답하기가 크리에이터에게 내놓을 후보 수.
    # 처음 3 이었던 이유는 Gemini judge 호출 수였다(3이면 답변당 LLM 5회, 무료 등급은 하루 수십 회).
    # jev 엔진에서는 판정이 Jev 라 그 제약이 없어 5 로 올렸다가(2026-10-31) 같은 날 3 으로 되돌렸다.
    # 실측(원티드 두 편 질문 8개): 겹치는 것과 답이 아닌 것을 걸러 내면 5개가 안 차는 질문이 많았다
    # (GEPA 질문은 1개). 답이 한두 곳에만 있는 짧은 영상에서 다섯 자리는 채울 거리가 없다.
    # 판정은 여전히 넉넉히 하고(proposals.MAX_SPANS) 이 값은 보여 줄 개수만 정한다.
    "SHORTS_ANSWER_CANDIDATES": "3",
    # 답하기에서 후보를 누가 만들고 판정하나.
    #   jev    — 코드가 자를 수 있는 범위를 전부 뽑고 Jev 가 판정한다. LLM 은 경로 판정(classify) 1회뿐
    #   gemini — rank(Gemini)가 후보 N 개를 계획하고 judge(Gemini)가 N 번 판정한다(2026-10 까지의 경로)
    # 🔴 gemini 를 지우지 않고 남기는 이유: Jev 는 한국어 정확도가 영어보다 낮다고 공식 문서가 적는다
    # (docs.typesafe.ai/models#language-support). 같은 질문을 두 엔진으로 돌려 비교할 수 있어야 한다.
    "SHORTS_ANSWER_ENGINE": "jev",
    # Jev(TypeSafe System One). 🔴 **버전을 고정한다** — 별칭(jev-latest)은 새 릴리스가 나오면 조용히
    # 옮겨 가고, 합격선(proposals.PASS)은 한 버전에 맞춰 잡은 값이다(docs.typesafe.ai/models#aliases).
    "SHORTS_JEV_MODEL": "jev-1.14.0",
    # 한 요청의 제한 시간(초). 판정 하나는 실측 229ms(2026-10-31, 한국어 대사 1개 + 질문 3개)이고
    # 『Jev 따라하기』 09-3 의 P99 는 네 번 모두 1초 아래였다. 위치 찾기(locate)는 대사 수백 줄을
    # 한 번에 보내 더 걸릴 수 있어 넉넉히 잡는다 — 못 받으면 그 답하기가 실패로 끝난다.
    "SHORTS_JEV_TIMEOUT_SEC": "15",
    # 공식 가격(docs.typesafe.ai/models, 2026-10-31): 입력 $0.042/1M, **출력은 무료**. Early Access 라 바뀔 수 있다.
    "SHORTS_PRICE_JEV_INPUT_USD_PER_1M": "0.042",
    # 유튜브 OAuth 의 돌아올 주소(tease §7-5). 🔴 Google Cloud 콘솔의 "승인된 리디렉션 URI" 와 **글자 하나까지**
    # 같아야 한다 — 다르면 동의 화면이 redirect_uri_mismatch 로 막힌다. 호스트도 맞춰야 한다: 스튜디오를
    # 127.0.0.1 로 열어 두고 localhost 로 돌아오면 세션 쿠키가 따라오지 않아 콜백이 401 이 된다(쿠키는 호스트별).
    "SHORTS_YOUTUBE_REDIRECT_URI": "http://localhost:8100/api/youtube/callback",
    "SHORTS_STORE_PROMPTS": "1",
    "SHORTS_RETRIEVAL_TOP_K": "5",
    "SHORTS_RETRIEVAL_MIN_SIM": "0.5",
    "SHORTS_API_HOST": "127.0.0.1",
    "SHORTS_API_PORT": "8100",
    "SHORTS_FFMPEG": "ffmpeg",
    "SHORTS_SUBTITLE_FONT": "Apple SD Gothic Neo",
    # Gemini 3.6 Flash 유료 등급. 공식 가격 페이지에서 확인함(2026-08-31):
    #   2026-12-31 까지 $0.75 / $3.75 → 2027-01-01 부터 $1.50 / $7.50 (2배)
    # 🔴 **무료 등급이면 실제 청구는 0 이다.** 그 경우 화면 숫자는 "유료였다면" 값이다.
    # Batch API 는 50% 라 쓰게 되면 여기도 바꿔야 한다.
    "SHORTS_PRICE_INPUT_USD_PER_1M": "0.75",
    "SHORTS_PRICE_OUTPUT_USD_PER_1M": "3.75",
    "SHORTS_USD_KRW": "1400",
    # Postgres 접속. 조각으로 받는 이유: compose 가 호스트(db)만 덮고 비밀번호는 db 컨테이너와
    # **같은 변수**(POSTGRES_PASSWORD, 공식 이미지가 읽는 이름)를 env_file 로 나눠 갖기 위해서다.
    # SHORTS_DATABASE_URL 을 주면 조각은 무시하고 그걸 쓴다(관리형 DB 등).
    "SHORTS_DB_HOST": "127.0.0.1",
    "SHORTS_DB_PORT": "5432",
    "SHORTS_DB_NAME": "shorts",
    "SHORTS_DB_USER": "shorts",
    "SHORTS_WORK_DIR": "work",
    # compose 가 `./backend/sources` 를 `/sources` 로 마운트한다. 호스트에서 uv 로 직접 띄워도
    # 같은 디렉터리를 보게 기본값을 맞춘다 — 두 실행 방식이 다른 폴더를 보면 "등록했는데 없다"가 된다.
    "SHORTS_SOURCE_DIR": "sources",
    # 세션 수명. 하루 작업을 한 번의 로그인으로 끝내되, 자리를 뜬 브라우저가 무기한
    # 열려 있지는 않을 만큼으로 잡았다. 2026-11-30(계정)부터는 **쓰지 않은 채** 이만큼 지나면 끝난다 —
    # 쓰는 동안은 만료를 밀고, 처음 로그인에서 30일이 지나면 다시 로그인한다(accounts/sessions.py).
    "SHORTS_SESSION_TTL_HOURS": "12",
    # 누구에게 가입을 여나(accounts/signup.py). invite = 초대 링크로만 · code = SHORTS_SIGNUP_CODE 를 아는 사람 · open = 누구나.
    # 🔴 기본이 invite 다. 설정을 빠뜨렸을 때 닫힌 쪽으로 간다 — 가입한 사람은 누구든 운영자의 모델 키와 워커를 쓴다.
    "SHORTS_SIGNUP_MODE": "invite",
    # 방문자 IP 를 어느 헤더에서 읽나(http/deps.client_ip). 로그인 잠금이 이 값으로 센다.
    #   x-real-ip        — nginx 뒤(NCP 시절). nginx 가 `$remote_addr` 로 덮어쓴다
    #   cf-connecting-ip — Cloudflare Tunnel 뒤(2026-11-15, 집 서버). Cloudflare 가 늘 덮어쓴다
    # 🔴 **하나만 믿는다.** 터널 뒤에서 X-Real-IP 를 믿으면 Cloudflare 는 그 헤더를 손대지 않고 넘기므로
    # 방문자가 아무 값이나 적어 한도를 피한다. nginx 뒤에서 CF-Connecting-IP 를 믿으면 반대가 된다.
    # 둘 다 보는 순간 둘 중 위조 가능한 쪽이 생긴다 — 배포마다 앞에 선 것 하나를 고른다.
    "SHORTS_CLIENT_IP_HEADER": "x-real-ip",
    # 빌드된 프론트(web/dist). 없으면 개발용 단일 페이지로 폴백한다 — node 빌드 없이도
    # 브라우저로 파이프라인 상태를 볼 수 있어야 디버깅이 된다.
    "SHORTS_WEB_DIR": "../web/dist",
}

# 이 주소에 바인딩하면 외부에서 닿지 않는다. 쿠키의 Secure 기본값이 여기서 갈린다(load).
LOOPBACK = {"127.0.0.1", "::1", "localhost"}

SIGNUP_MODES = ("invite", "code", "open")


def _signup_mode(raw: str) -> str:
    """🔴 오타를 기동 시점에 막는다. 모르는 값을 조용히 기본값으로 바꾸면 "code 로 열었다" 고 믿은 서버가 닫혀 있고,
    거꾸로 `opne` 같은 오타가 open 으로 읽히는 구현이면 문이 열린다. 둘 다 일어나지 않게 거절한다."""
    mode = raw.strip().lower()
    if mode not in SIGNUP_MODES:
        raise ValueError(f"SHORTS_SIGNUP_MODE 는 {' · '.join(SIGNUP_MODES)} 중 하나여야 합니다: {raw!r}")
    return mode

# 🔴 X-Forwarded-For 는 넣지 않는다. 앞단(nginx·Cloudflare)이 클라이언트가 보낸 값 **뒤에 덧붙이는**
# 헤더라 첫 항목을 아무나 적을 수 있다. 여기 있는 둘은 앞단이 통째로 **덮어쓰는** 헤더다.
CLIENT_IP_HEADERS = ("x-real-ip", "cf-connecting-ip")


def _client_ip_header(raw: str) -> str:
    """오타를 기동 시점에 막는다. 틀린 이름을 조용히 받으면 헤더가 늘 비어 소켓 주소(앞단 프록시)로
    떨어지고, 전 방문자가 한 IP 로 묶여 질문 한도와 로그인 잠금을 다 같이 맞는다 — 그런데 겉으론 멀쩡하다.
    """
    name = raw.strip().lower()
    if name not in CLIENT_IP_HEADERS:
        raise ValueError(f"SHORTS_CLIENT_IP_HEADER 는 {' · '.join(CLIENT_IP_HEADERS)} 중 하나여야 합니다: {raw!r}")
    return name


def _load_dotenv(path: Path) -> None:
    # 이미 셸에 있는 값이 우선이다 — .env 는 로컬 기본값일 뿐이라 CI/운영에서 덮어쓸 수 있어야 한다.
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def _resolve(value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else BACKEND_ROOT / p


@dataclass(frozen=True)
class Config:
    gemini_api_key: str
    gemini_model: str
    whisper_model: str
    embed_model: str
    embed_dim: int
    cluster_theta: float
    teaser_max_sec: float
    chunk_max_sec: float
    answer_candidates: int
    store_prompts: bool
    retrieval_top_k: int
    retrieval_min_sim: float
    api_host: str
    api_port: int
    session_ttl_hours: int
    cookie_secure: bool
    web_dir: Path
    ffmpeg_bin: str
    subtitle_font: str
    price_input_usd_per_1m: float
    price_output_usd_per_1m: float
    usd_krw: float
    # postgresql://user:pass@host:port/dbname. 🔴 로그에 찍지 않는다 — 비밀번호가 들어 있다.
    database_url: str
    # 🔴 파일의 **뿌리**다(2026-12-01, update_plan D21). 코드는 이것을 직접 쓰지 않고 아래의 `work_dir` · `source_dir`
    # (지금 워크스페이스의 폴더)를 쓴다. 뿌리를 쓰는 곳은 `sm doctor` 와 옛 파일 옮기기(`pipeline/media.adopt`)뿐이다.
    work_root: Path
    source_root: Path
    # 🔴 기본값이 있는 필드라 맨 뒤다(dataclass 규칙). 서버만 이 값을 쓴다 — CLI·테스트는 기본 8.
    db_pool_max: int = 8
    # Jev. 기본값을 두는 이유는 위와 같다(dataclass 규칙) — 값은 load() 가 늘 채운다.
    answer_engine: str = "jev"
    jev_api_key: str = ""
    jev_model: str = "jev-1.14.0"
    jev_timeout_sec: float = 15.0
    price_jev_input_usd_per_1m: float = 0.042
    # 유튜브 업로드(tease §7-5). 앱의 자격 증명이다 — 채널의 것(refresh token)은 DB 에 있다.
    # 🔴 시크릿은 로그·응답에 싣지 않는다. 비어 있으면 [채널 연결] 이 400 으로 이유를 말한다.
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_redirect_uri: str = "http://localhost:8100/api/youtube/callback"
    # 방문자 IP 를 읽는 헤더(소문자). 고를 수 있는 값은 CLIENT_IP_HEADERS 뿐이다 — DEFAULTS 주석.
    client_ip_header: str = "x-real-ip"
    # 가입 문(accounts/signup.py). 🔴 코드는 로그 · 응답에 싣지 않는다. mode 가 code 인데 코드가 짧으면 서버가 뜨지 않는다.
    signup_mode: str = "invite"
    signup_code: str = ""
    # CLI 가 일할 워크스페이스(id). `sm --workspace <id> …` 가 없을 때 읽는다 — 서버(`sm serve`)는 쓰지 않는다:
    # 요청의 워크스페이스는 주소가 정한다. 비어 있으면 영상을 만지는 CLI 명령이 거절한다(cli/main.py).
    workspace: str = ""

    @property
    def public_origin(self) -> str:
        """사람이 스튜디오를 여는 주소(`https://호스트`). 운영자에게 링크를 찍어 줄 때 쓴다(`sm user reset-link`).

        따로 설정을 두지 않고 유튜브 콜백 주소에서 읽는다 — 그 주소의 호스트가 곧 스튜디오를 여는 호스트여야 하기
        때문이다(세션 쿠키가 호스트별이라 다르면 연결이 안 된다, `youtube_channel.check_host`).
        """
        from urllib.parse import urlsplit

        parts = urlsplit(self.youtube_redirect_uri)
        return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""

    # ---- 워크스페이스의 폴더 ------------------------------------------------------
    # 🔴 파일은 행 수준 보안이 닿지 않는다. 그래서 **폴더로 가른다**: 원본은 `<source_root>/w/<워크스페이스>/`,
    # 산출물은 `<work_root>/w/<워크스페이스>/`. 경로를 짓는 코드(30여 곳)와 경로를 가두는 검사(`media.resolve` ·
    # `ingest.resolve_source_path` · `media.remove_files`)가 전부 `cfg.work_dir` · `cfg.source_dir` 를 읽으므로,
    # 이 둘이 워크스페이스의 폴더를 돌려주면 나열 · 등록 · 삭제 · 용량이 한꺼번에 그 폴더 안으로 닫힌다.
    # DB 의 상대경로는 **이 폴더 기준**이다 — 그래서 남의 폴더를 가리키는 행을 만들 수 없고, 옛 행도 그대로 읽힌다.
    # 🔴 워크스페이스 없이 부르면 거절한다. 조용히 뿌리를 돌려주면 그 코드는 모든 워크스페이스의 파일을 본다.
    WORKSPACE_FOLDER = "w"

    def _home(self, root: Path) -> Path:
        from .db import store  # 순환 import 를 피한다 — store 가 config 를 읽지는 않지만 층은 config 가 아래다

        workspace_id = store.current_workspace()
        if not workspace_id:
            raise RuntimeError("워크스페이스 없이 파일 경로를 짓지 않는다 — store.use_workspace 안에서 부른다")
        return root / self.WORKSPACE_FOLDER / str(workspace_id)

    @property
    def work_dir(self) -> Path:
        """지금 워크스페이스의 산출물 폴더."""
        return self._home(self.work_root)

    @property
    def source_dir(self) -> Path:
        """지금 워크스페이스의 원본 폴더."""
        return self._home(self.source_root)

    # ---- DB 에 저장되는 파일 경로 ------------------------------------------------
    # 🔴 DB 에는 **상대경로**를 넣는다. 원본은 source_dir 기준, 파생물(청크·클립)은 work_dir 기준.
    # 절대경로를 넣었다가 레포를 옮기자 다섯 행이 전부 깨졌고(2026-09-04), 호스트(`~/dev/...`)와
    # 컨테이너(`/sources`, `/data/work`)는 애초에 경로가 다르다. 상대경로면 DB 파일을 어디로
    # 들고 가도 그대로 읽힌다. 절대경로가 들어 있으면 그대로 쓴다 — 옛 DB 를 위한 폴백이다.

    def source_file(self, stored: str) -> Path:
        p = Path(stored)
        return p if p.is_absolute() else self.source_dir / p

    def work_file(self, stored: str) -> Path:
        p = Path(stored)
        return p if p.is_absolute() else self.work_dir / p

    def store_source(self, path: Path) -> str:
        return _relative_or_absolute(path, self.source_dir)

    def store_work(self, path: Path) -> str:
        return _relative_or_absolute(path, self.work_dir)


def _relative_or_absolute(path: Path, root: Path) -> str:
    """root 아래면 posix 상대경로, 아니면 절대경로 문자열.

    root 밖 파일은 원래 가드(ingest.resolve_source_path·media.resolve)가 막으니 여기 오면
    안 되지만, 왔을 때 조용히 잘못된 상대경로를 만드는 것보다 절대경로로 남기는 편이 낫다.
    """
    resolved = path.resolve()
    root = root.resolve()
    if resolved.is_relative_to(root):
        return resolved.relative_to(root).as_posix()
    return str(resolved)


def database_url_from_env(get) -> str:
    explicit = os.environ.get("SHORTS_DATABASE_URL")
    if explicit:
        return explicit
    password = os.environ.get("POSTGRES_PASSWORD", "")
    auth = quote(get("SHORTS_DB_USER"), safe="")
    if password:
        auth += ":" + quote(password, safe="")
    return f"postgresql://{auth}@{get('SHORTS_DB_HOST')}:{get('SHORTS_DB_PORT')}/{get('SHORTS_DB_NAME')}"


def load() -> Config:
    _load_dotenv(BACKEND_ROOT / ".env")
    get = lambda k: os.environ.get(k) or DEFAULTS[k]  # noqa: E731
    api_host = get("SHORTS_API_HOST")
    # 🔴 Secure 쿠키는 https 에서만 저장된다. 로컬(http://127.0.0.1)에 켜면 브라우저가
    # 쿠키를 조용히 버려서 "로그인은 되는데 계속 로그인 화면"이 된다. 그래서 기본값을
    # 바인딩 주소에서 유도한다 — 루프백이면 끄고, 외부에 열면(=앞단 TLS 뒤) 켠다.
    cookie_secure = os.environ.get("SHORTS_COOKIE_SECURE")
    return Config(
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        gemini_model=get("SHORTS_GEMINI_MODEL"),
        whisper_model=get("SHORTS_WHISPER_MODEL"),
        embed_model=get("SHORTS_EMBED_MODEL"),
        embed_dim=int(get("SHORTS_EMBED_DIM")),
        cluster_theta=float(get("SHORTS_CLUSTER_THETA")),
        teaser_max_sec=float(get("SHORTS_TEASER_MAX_SEC")),
        chunk_max_sec=float(get("SHORTS_CHUNK_MAX_SEC")),
        answer_candidates=max(1, int(get("SHORTS_ANSWER_CANDIDATES"))),
        store_prompts=get("SHORTS_STORE_PROMPTS") not in ("0", "false", "False", ""),
        retrieval_top_k=int(get("SHORTS_RETRIEVAL_TOP_K")),
        retrieval_min_sim=float(get("SHORTS_RETRIEVAL_MIN_SIM")),
        api_host=api_host,
        api_port=int(get("SHORTS_API_PORT")),
        session_ttl_hours=max(1, int(get("SHORTS_SESSION_TTL_HOURS"))),
        cookie_secure=(
            cookie_secure.strip().lower() in ("1", "true", "yes")
            if cookie_secure
            else api_host not in LOOPBACK
        ),
        web_dir=_resolve(get("SHORTS_WEB_DIR")),
        ffmpeg_bin=get("SHORTS_FFMPEG"),
        subtitle_font=get("SHORTS_SUBTITLE_FONT"),
        price_input_usd_per_1m=float(get("SHORTS_PRICE_INPUT_USD_PER_1M")),
        price_output_usd_per_1m=float(get("SHORTS_PRICE_OUTPUT_USD_PER_1M")),
        usd_krw=float(get("SHORTS_USD_KRW")),
        database_url=database_url_from_env(get),
        db_pool_max=max(1, int(get("SHORTS_DB_POOL_MAX"))),
        work_root=_resolve(get("SHORTS_WORK_DIR")),
        source_root=_resolve(get("SHORTS_SOURCE_DIR")),
        answer_engine=_engine(get("SHORTS_ANSWER_ENGINE")),
        jev_api_key=os.environ.get("JEV_API_KEY", ""),
        jev_model=get("SHORTS_JEV_MODEL"),
        jev_timeout_sec=max(1.0, float(get("SHORTS_JEV_TIMEOUT_SEC"))),
        price_jev_input_usd_per_1m=float(get("SHORTS_PRICE_JEV_INPUT_USD_PER_1M")),
        youtube_client_id=os.environ.get("SHORTS_YOUTUBE_CLIENT_ID", "").strip(),
        youtube_client_secret=os.environ.get("SHORTS_YOUTUBE_CLIENT_SECRET", "").strip(),
        youtube_redirect_uri=get("SHORTS_YOUTUBE_REDIRECT_URI").strip(),
        client_ip_header=_client_ip_header(get("SHORTS_CLIENT_IP_HEADER")),
        signup_mode=_signup_mode(get("SHORTS_SIGNUP_MODE")),
        signup_code=os.environ.get("SHORTS_SIGNUP_CODE", "").strip(),
        workspace=os.environ.get("SHORTS_WORKSPACE", "").strip(),
    )


ANSWER_ENGINES = ("jev", "gemini")


def _engine(value: str) -> str:
    """🔴 오타를 기동 시점에 막는다. 모르는 값을 조용히 기본값으로 바꾸면 "gemini 로 돌렸다" 고
    믿은 비교가 실제로는 jev 끼리의 비교가 된다."""
    engine = value.strip().lower()
    if engine not in ANSWER_ENGINES:
        raise ValueError(f"SHORTS_ANSWER_ENGINE 은 {'/'.join(ANSWER_ENGINES)} 중 하나다: {value!r}")
    return engine
