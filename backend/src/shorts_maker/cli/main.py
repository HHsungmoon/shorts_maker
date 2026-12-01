import argparse
import dataclasses
import getpass
import json
import sys
import uuid
from pathlib import Path

import psycopg

from .. import accounts, config, doctor
from ..accounts import resets, users, workspaces
from ..adapters import ffmpeg, gemini
from ..answers import clusters, demo, embeddings
from ..pipeline import captions, concepts, cutting, ingest, ranking, render, segmentation, stt, transcripts
from ..db import store


# 🔴 database_url 은 출력하지 않는다 — 비밀번호가 들어 있다. 어디에 붙었는지는 doctor 가 호스트·DB 명만 보여준다.
DB_DOWN_HINT = "Postgres 에 붙지 못했다 — docker compose up -d db"


def _cmd_db_init(cfg: config.Config) -> int:
    # 마이그레이션 파일을 번호 순으로 적용한다(store.apply_schema). 이미 적용된 건 건너뛰므로 여러 번 돌려도 된다.
    # 관리 연결 — 마이그레이션은 DDL 이라 앱 역할로 못 돈다(db/store.py).
    with store.admin(cfg.database_url) as conn:
        version = store.apply_schema(conn)
        tables = store.existing_tables(conn)
    print(f"schema v{version} · 테이블 {len(tables)}개: {', '.join(tables)}")
    return 0


def _cmd_db_status(cfg: config.Config) -> int:
    # SQLite 시절의 "파일이 있나" 검사는 접속 시도로 바뀌었다. 실패의 대부분은 db 컨테이너가 안 떠 있는 것.
    try:
        # 관리 연결 — 행 수는 서버 전체(전 워크스페이스)를 센다.
        with store.admin(cfg.database_url) as conn:
            version = store.schema_version(conn)
            counts = store.row_counts(conn)
    except psycopg.OperationalError:
        print(DB_DOWN_HINT)
        return 1
    print(f"schema v{version}")
    if not counts:
        print("테이블 없음 — `sm db init` 으로 만든다")
        return 1
    for table, n in counts.items():
        print(f"  {table:<17} {n}")
    return 0


def _cmd_db_reset(cfg: config.Config, confirmed: bool) -> int:
    if not confirmed:
        # 되돌릴 수 없는 삭제라 기본값으로 두지 않는다. A 단계에선 자주 쓰지만 자주 쓴다고
        # 안전해지는 건 아니다.
        print("public 스키마를 통째로 지우고(drop schema public cascade) 다시 만든다 — 되돌릴 수 없다."
              " 실행하려면 --yes 를 붙인다")
        return 1
    store.reset(cfg.database_url)
    print("public 스키마 삭제 완료 — 되돌릴 수 없다")
    return _cmd_db_init(cfg)


def _cmd_source_add(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        source_id = ingest.add_source(
            conn, cfg, args.path, args.title, args.type, args.origin, args.context,
            stt.check_language(args.language),
        )
        row = conn.execute("select * from sources where id = %s", (source_id,)).fetchone()
    minutes, seconds = divmod(int(row["duration_sec"]), 60)
    print(f"source {source_id} 등록: {row['title']}")
    print(f"  type   {row['content_type']}")
    print(f"  길이   {minutes}분 {seconds}초")
    print(f"  path   {cfg.source_file(row['path'])}")
    print(f"  origin {row['origin'] or '-'}")
    return 0


def _cmd_source_list(cfg: config.Config) -> int:
    with store.connect(cfg.database_url) as conn:
        rows = conn.execute(
            "select id, title, content_type, duration_sec, status from sources order by id"
        ).fetchall()
    if not rows:
        print("등록된 원본 없음 — `sm source add` 로 추가한다")
        return 1
    for r in rows:
        minutes = int(r["duration_sec"] or 0) // 60
        print(f"  [{r['id']}] {r['title']}  ({r['content_type']}, {minutes}분, {r['status']})")
    return 0


def _cmd_chunk_add(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        made = ingest.add_chunks(
            conn, cfg, args.source_id, args.start, args.end, replace=args.replace
        )
        rows = conn.execute(
            "select idx, start_sec, end_sec from chunks where source_id = %s order by idx",
            (args.source_id,),
        ).fetchall()
    # 🔴 청크 개수는 메모리 상한이 정한다 — 사용자가 고르는 값이 아니다(ingest.plan_chunks).
    print(f"조각 {len(made)}개 생성")
    for row in rows:
        print(f"  [{row['idx']}] {row['start_sec']:.0f}s ~ {row['end_sec']:.0f}s"
              f" ({(row['end_sec'] - row['start_sec']) / 60:.0f}분)")
    return 0


def _cmd_chunk_list(cfg: config.Config, source_id: int | None) -> int:
    query = "select * from chunks"
    params: tuple = ()
    if source_id is not None:
        query += " where source_id = %s"
        params = (source_id,)
    with store.connect(cfg.database_url) as conn:
        rows = conn.execute(query + " order by source_id, idx", params).fetchall()
    if not rows:
        print("청크 없음 — `sm chunk add` 로 만든다")
        return 1
    for r in rows:
        span = (r["end_sec"] - r["start_sec"]) / 60
        print(f"  [{r['id']}] source {r['source_id']} idx {r['idx']}  "
              f"{r['start_sec']:.0f}s~{r['end_sec']:.0f}s ({span:.1f}분)  {r['path']}")
    return 0


def _cmd_stt_run(cfg: config.Config, args) -> int:
    # 🔴 같은 오디오는 한 번뿐이다(tease §5-1) — 다 들었으면 SttError 로 한 줄 안내하고 끝난다. --force 는 없다.
    with store.connect(cfg.database_url) as conn:
        results = stt.run_for_source(conn, cfg, args.source_id, args.model, args.prompt, args.language)
    if not results:
        print(f"source {args.source_id} · 들을 범위가 없다")
        return 0
    seconds = sum(r.transcribe_ms for r in results) / 1000
    print(f"source {args.source_id} · {results[0].model} · 범위 {len(results)}개")
    print(f"  발화   {sum(len(r.rows) for r in results)}개 (transcripts 의 whisper 에 보관)")
    print(f"  전사   {seconds:.0f}초")
    return 0


def _cmd_caption_run(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        result = captions.run_for_source(conn, cfg, args.source_id)
    print(f"source {args.source_id} · 유튜브 자막({result['language']})")
    print(f"  발화   영상 전체 {result['captions']}개 중 분석 범위 {result['utterances']}개 (단어 {result['words']}개)")
    print(f"  뺀 것  군말 {result['fillers']} · 소리 표시 {result['sounds']} · 범위 밖 발화 {result['outside']}")
    print(f"  교정   {result['fixed']}곳")
    print(f"  번호   구간 {result['remapped_segments']}개 · 클립 조각 {result['remapped_clip_parts']}개를 시각으로 다시 맞춤")
    return 0


def _cmd_stt_show(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        rows = conn.execute(
            "select * from utterances where chunk_id = %s order by idx limit %s",
            (args.chunk_id, args.limit),
        ).fetchall()
        total = conn.execute(
            "select count(*) as n from utterances where chunk_id = %s", (args.chunk_id,)
        ).fetchone()["n"]
    if not rows:
        print(f"chunk {args.chunk_id} 에 발화 없음 — `sm stt run {args.chunk_id}`")
        return 1
    for r in rows:
        flag = " ⚠" if (r["avg_logprob"] or 0) < -1.0 else ""
        print(f"  [{r['idx']:>3}] {r['start_sec']:>7.1f}~{r['end_sec']:>7.1f}  {r['text']}{flag}")
    print(f"\n  총 {total}개 (⚠ = avg_logprob < -1.0, 환각 의심)")
    return 0


def _cmd_segment_run(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        segments = segmentation.run_for_source(conn, cfg, args.source_id, args.force)
    print(f"source {args.source_id} · 구간 {len(segments)}개")
    for segment in segments:
        length = segment["end_sec"] - segment["start_sec"]
        print(f"  [{segment['idx']}] {segment['start_sec']:.0f}~{segment['end_sec']:.0f}s ({length:.0f}s)")
        print(f"      {segment['description']}")
    return 0


def _cmd_segment_list(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        rows = conn.execute(
            "select * from segments where chunk_id = %s order by idx", (args.chunk_id,)
        ).fetchall()
    if not rows:
        print(f"chunk {args.chunk_id} 에 구간 없음 — `sm segment run {args.chunk_id}`")
        return 1
    for r in rows:
        print(f"  [{r['idx']}] {r['start_sec']:.0f}~{r['end_sec']:.0f}s  {r['description']}")
    return 0


def _cmd_segment_add(cfg: config.Config, args) -> int:
    """LLM 없이 구간을 직접 만든다. 관리자가 직접 지점을 고르는 경로이기도 하다."""
    with store.connect(cfg.database_url) as conn:
        bounds = conn.execute(
            "select min(idx) as lo, max(idx) as hi from utterances where chunk_id = %s", (args.chunk_id,)
        ).fetchone()
        if bounds["lo"] is None:
            raise segmentation.SegmentationError(f"chunk {args.chunk_id} 에 발화가 없다")
        if not (bounds["lo"] <= args.from_utterance <= args.to_utterance <= bounds["hi"]):
            raise segmentation.SegmentationError(
                f"발화 범위가 잘못됐다: {args.from_utterance}~{args.to_utterance}"
                f" (허용 {bounds['lo']}~{bounds['hi']})"
            )
        span = conn.execute(
            "select min(start_sec) as s, max(end_sec) as e from utterances"
            " where chunk_id = %s and idx between %s and %s",
            (args.chunk_id, args.from_utterance, args.to_utterance),
        ).fetchone()
        idx = conn.execute(
            "select coalesce(max(idx) + 1, 0) as n from segments where chunk_id = %s", (args.chunk_id,)
        ).fetchone()["n"]
        segment_id = conn.execute(
            """insert into segments (chunk_id, idx, start_sec, end_sec, description,
                                     describe_model, start_utterance_idx, end_utterance_idx)
               values (%s, %s, %s, %s, %s, 'manual', %s, %s) returning id""",
            (args.chunk_id, idx, span["s"], span["e"], args.summary,
             args.from_utterance, args.to_utterance),
        ).fetchone()["id"]
        conn.commit()
    print(f"segment {segment_id} (idx {idx}) · {span['s']:.0f}~{span['e']:.0f}s"
          f" · 발화 {args.from_utterance}~{args.to_utterance}")
    return 0


def _cmd_run_create(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        run_id = conn.execute(
            "insert into runs (source_id, status) values (%s, 'DONE') returning id", (args.source_id,)
        ).fetchone()["id"]
        conn.commit()
    print(f"run {run_id} (수동 — rank 없이 만든 run)")
    return 0


def _cmd_rank_run(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        run_id = ranking.run_for_source(conn, cfg, args.source_id, args.criteria, args.concept)
        row = conn.execute("select ranked from runs where id = %s", (run_id,)).fetchone()
    data = row["ranked"]  # jsonb — psycopg 가 dict 로 준다
    print(f"run {run_id}")
    print("  순위:")
    for r in data["ranked"]:
        print(f"    [{r['idx']}] {r['score']}점 — {r['reason']}")
    if data["excluded"]:
        print("  자립성 관문에서 제외:")
        for e in data["excluded"]:
            print(f"    [{e['idx']}] {e['reason']}")
    return 0


def _cmd_clip_add(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        manual = (args.from_utterance, args.to_utterance)
        clip_id = cutting.run_for_segment(conn, cfg, args.run_id, args.segment_id, None, manual)
        row = conn.execute("select * from clips where id = %s", (clip_id,)).fetchone()
    print(f"clip {clip_id} · {row['start_sec']:.1f}~{row['end_sec']:.1f}s"
          f" ({row['end_sec'] - row['start_sec']:.0f}초)")
    return 0


def _cmd_render(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        out = render.run_for_clip(conn, cfg, args.clip_id, args.force, not args.no_subtitles)
        call = conn.execute(
            "select latency_ms, params from stage_calls where stage = 'render' order by id desc limit 1"
        ).fetchone()
    size_mb = out.stat().st_size / 1024 / 1024
    params = call["params"] or {}  # jsonb — 이미 dict, 비-LLM 단계라도 render 는 params 를 남긴다
    print(f"clip {args.clip_id} 렌더 완료")
    print(f"  {out}")
    print(f"  {size_mb:.1f} MB · {call['latency_ms'] / 1000:.1f}s")
    print(f"  자막 {'번인 ' + str(params.get('cues')) + '장' if params.get('subtitles') else '없음'}")
    return 0


def _cmd_clip_list(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        rows = conn.execute(
            "select cl.*, sg.description from clips cl join segments sg on sg.id = cl.segment_id"
            " order by cl.id"
        ).fetchall()
    if not rows:
        print("클립 없음")
        return 1
    for r in rows:
        mark = "렌더됨" if r["rendered"] else "미렌더"
        print(f"  [{r['id']}] {r['start_sec']:.0f}~{r['end_sec']:.0f}s"
              f" ({r['end_sec'] - r['start_sec']:.0f}초) {mark}  {r['reason']}")
    return 0


# ---------------------------------------------------------------- 데모 리허설

def _cmd_tease_check(cfg: config.Config, args) -> int:
    """데모 전에 한 번 돌린다. 🔴 무대에서 "어, 왜 안 되지" 를 여기서 먼저 만난다."""
    with store.connect(cfg.database_url) as conn:
        steps = demo.check(conn, args.source_id)
    blocked = 0
    for step in steps:
        mark = "OK  " if step["ok"] else "막힘"
        if not step["ok"]:
            blocked += 1
        print(f"[{mark}] {step['step']}. {step['name']}")
        print(f"        {step['note']}")
    print()
    if blocked:
        print(f"🔴 {blocked}단계가 막혀 있다. 위 설명을 보고 준비한다.")
    else:
        print(f"{len(steps)}단계가 전부 준비됐다.")
    # 🔴 막힌 게 있어도 0 으로 끝낸다 — 점검 도구가 실패한 게 아니라 **점검 결과를 보고한 것**이다.
    return 0


def _cmd_tease_seed(cfg: config.Config, args) -> int:
    path = Path(args.file) if args.file else EVAL_PATH
    if not path.is_file():
        print(f"질문 파일이 없다: {path}", file=sys.stderr)
        return 2
    questions = demo.load_questions(path)
    if args.limit:
        questions = questions[: args.limit]
    with store.connect(cfg.database_url) as conn:
        if conn.execute("select 1 from sources where id = %s", (args.source_id,)).fetchone() is None:
            print(f"source {args.source_id} 없음", file=sys.stderr)
            return 2
        counted = demo.seed(conn, args.source_id, questions)
        conn.commit()
    print(f"질문 {counted['questions']}개를 넣었다 ({path.name})")
    print("🔴 [집계]는 하지 않았다 — 그 버튼을 누르는 것이 데모 2단계다.")
    return 0


def _cmd_tease_unseed(cfg: config.Config, args) -> int:
    """리허설 흔적만 걷어낸다. 🔴 진짜 시청자 질문과 섞이면 수요 순위가 거짓이 된다 —
    그건 이 제품이 화면에서 보여주려는 바로 그 숫자다."""
    with store.connect(cfg.database_url) as conn:
        counted = demo.unseed(conn, args.source_id)
        conn.commit()
    for label, n in counted.items():
        print(f"  {label:18s} {n}행 삭제")
    return 0


def _cmd_tease_reset(cfg: config.Config, args) -> int:
    """🔴 되돌릴 수 없다. 그래서 무엇이 남고 무엇이 지워지는지 먼저 보여준다."""
    if not args.yes:
        print(f"source {args.source_id} — {demo.RESET_NOTE}")
        print("정말 지우려면 --yes 를 준다.")
        return 1
    with store.connect(cfg.database_url) as conn:
        counted = demo.reset(conn, args.source_id)
        conn.commit()
    for label, n in counted.items():
        print(f"  {label:18s} {n}행 삭제")
    print("영상 준비물(청크·발화·구간·구간 임베딩)은 그대로다.")
    return 0


# ---------------------------------------------------------------- 계정 · 워크스페이스 (2026-11-30, update_plan D19)
#
# 운영자의 손이다. 화면에는 없는 일을 여기서 한다 — 첫 계정 만들기(가입 문이 닫혀 있어도 된다) · 비밀번호 재설정 링크 ·
# 계정 정지 · 둘러보기 계정과 그 계정이 볼 곳. 서버에 셸로 들어온 사람만 부를 수 있다는 것이 권한 검사다.
#
# 🔴 연결은 `store.connect` 다 — 관리 연결(`store.admin`)이 아니다. 계정 쪽 테이블에는 정책이 없어서 앱 역할로 읽고 쓴다.
#    워크스페이스를 정하지 않은 연결이라 영상 쪽 테이블은 0행이다 — 이 명령들이 그쪽을 볼 일이 없다.

def _find_user(conn: psycopg.Connection, email: str | None, guest: bool) -> dict:
    """명령이 가리키는 계정. `--guest` 면 둘러보기 계정이다(이메일이 없어 달리 부를 이름이 없다)."""
    if guest and email:
        # 🔴 둘 중 하나를 조용히 버리지 않는다. `sm user disable kim@… --guest` 가 이메일을 버리면 운영자가 가리킨
        #    사람이 아니라 둘러보기 계정이 정지된다.
        raise accounts.AccountError(f"--guest 와 이메일({email})을 같이 적지 않는다 — 둘러보기 계정에는 이메일이 없다")
    if guest:
        found = users.guest(conn)
        if found is None:
            raise accounts.Missing("둘러보기 계정이 없다 — `sm user create --guest` 로 만든다")
        return found
    if not email:
        raise accounts.AccountError("이메일을 적거나 --guest 를 붙인다")
    found = users.by_email(conn, email)
    if found is None:
        raise accounts.Missing(f"그런 계정이 없다: {email}")
    return found


def _workspace_arg(conn: psycopg.Connection, raw: str) -> dict:
    """명령줄의 워크스페이스 id. 꼴이 틀리거나 없으면 할 일을 알려 준다."""
    try:
        workspace_id = str(uuid.UUID(raw))
    except ValueError as exc:
        raise accounts.Missing(f"워크스페이스 id 의 꼴이 아니다: {raw} — `sm workspace list` 에서 고른다") from exc
    found = workspaces.get(conn, workspace_id)
    if found is None:
        raise accounts.Missing(f"그런 워크스페이스가 없다: {raw} — `sm workspace list` 에서 고른다")
    return found


def _ask_password() -> str:
    # 🔴 비밀번호를 인자로 받지 않는다 — 셸 기록과 `ps` 에 남는다. 화면에도 찍지 않는다(getpass).
    first = getpass.getpass("비밀번호: ")
    if getpass.getpass("한 번 더: ") != first:
        raise accounts.AccountError("두 번 적은 비밀번호가 다르다")
    return first


def _cmd_user_create(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        if args.guest:
            user = users.create_guest(conn)
            print(f"둘러보기 계정을 만들었다: {user['id']}")
            print("  아직 아무 데도 속하지 않아 볼 것이 없다 — `sm member add <워크스페이스 id> --guest` 로 보여 줄 곳을 정한다")
            return 0
        if not args.email:
            raise accounts.AccountError("이메일을 적는다: sm user create <email> [--name 이름]")
        # 이름을 안 주면 이메일의 앞부분을 쓴다. 들어와서 고칠 수 있다(화면의 내 계정).
        name = args.name or args.email.split("@")[0]
        user = users.create(conn, args.email, name, _ask_password())
        print(f"계정을 만들었다: {user['email']} ({user['name']}) · {user['id']}")
        # 🔴 가입(signup.register)과 달리 워크스페이스를 만들지 않는다. 운영자는 대개 이미 있는 워크스페이스
        #    (027 의 "기본 워크스페이스")에 owner 를 세우려고 이 명령을 쓴다.
        print("  들어갈 곳: `sm member add <워크스페이스 id> <email> owner` 또는 `sm workspace create <이름> --owner <email>`")
    return 0


def _cmd_user_list(cfg: config.Config) -> int:
    with store.connect(cfg.database_url) as conn:
        found = users.everyone(conn)
        for user in found:
            state = "정지" if user["disabled_at"] else ("둘러보기" if user["guest"] else "")
            where = ", ".join(f"{w['name']}({w['role']})" for w in workspaces.of_user(conn, user["id"])) or "소속 없음"
            print(f"{user['id']}  {user['email'] or '-':<32} {user['name']:<14} {state:<6} {where}")
    if not found:
        print("계정이 없다 — `sm user create <email>` 로 첫 계정을 만든다")
    return 0


def _cmd_user_reset_link(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        user = _find_user(conn, args.email, guest=False)
        token = resets.issue(conn, user["id"])
    # 🔴 토큰은 `#` 뒤에 싣는다 — 서버로 가지 않는 자리라 접근 로그에 남지 않는다(accounts/resets.py).
    origin = cfg.public_origin or "http://localhost:8100"
    print(f"{user['email']} 의 재설정 링크 — {resets.TTL_MINUTES}분 동안 한 번만 쓸 수 있다. 앞서 만든 링크는 죽었다.")
    print(f"  {origin}/studio/reset#{token}")
    print("  🔴 이 링크를 가진 사람이 그 계정의 비밀번호를 정한다. 당사자에게만 전한다.")
    return 0


def _cmd_user_disable(cfg: config.Config, args, disabled: bool) -> int:
    with store.connect(cfg.database_url) as conn:
        user = _find_user(conn, args.email, args.guest)
        users.set_disabled(conn, user["id"], disabled)
    who = user["email"] or "둘러보기 계정"
    print(f"{who} 을(를) 정지했다 — 열려 있던 세션도 끊었다" if disabled else f"{who} 의 정지를 풀었다")
    return 0


def _cmd_workspace_list(cfg: config.Config) -> int:
    with store.connect(cfg.database_url) as conn:
        found = workspaces.everything(conn)
    for workspace in found:
        # owner 가 없는 워크스페이스는 누구에게도 보이지 않는다 — 027 이 만든 "기본 워크스페이스" 가 그 상태로 시작한다.
        note = "  ← owner 없음: `sm member add <id> <email> owner`" if not workspace["owners"] else ""
        print(f"{workspace['id']}  {workspace['name']:<28} 멤버 {workspace['members']}{note}")
    if not found:
        print("워크스페이스가 없다 — `sm db init` 이 기본 워크스페이스를 만든다")
    return 0


def _cmd_workspace_create(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        owner = _find_user(conn, args.owner, guest=False)
        # 운영자가 만드는 것은 한 사람당 상한(화면에서 만들 때의 것)을 세지 않는다.
        made = workspaces.create(conn, args.name, owner["id"], enforce_limit=False)
    print(f"워크스페이스를 만들었다: {made['name']} · {made['id']} (owner {owner['email']})")
    return 0


def _cmd_member_add(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        workspace = _workspace_arg(conn, args.workspace_id)
        email, role = args.email, args.role
        if args.guest and role is None and email in workspaces.ROLES:
            # `sm member add <ws> --guest editor` — argparse 는 자리 순서대로 채워서 역할이 이메일 칸에 들어온다.
            # 🔴 버리면 운영자가 적은 역할이 말없이 무시된다(2026-12-01 에 그렇게 viewer 로 들어갔다). 역할로 읽는다 —
            #    viewer 가 아니면 `add_member` 가 거절한다.
            email, role = None, email
        user = _find_user(conn, email, args.guest)
        # 둘러보기 계정은 viewer 로만 들어간다(workspaces._check_role). 역할을 안 적으면 그 값이다.
        role = role or (workspaces.VIEWER if args.guest else None)
        if role is None:
            raise accounts.AccountError(f"역할을 적는다: {' · '.join(workspaces.ROLES)}")
        workspaces.add_member(conn, workspace["id"], user["id"], role)
    print(f"{user['email'] or '둘러보기 계정'} → {workspace['name']} ({role})")
    return 0


def _cmd_member_list(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        workspace = _workspace_arg(conn, args.workspace_id)
        found = workspaces.members(conn, workspace["id"])
    print(f"{workspace['name']} · 멤버 {len(found)}")
    for member in found:
        print(f"  {member['role']:<7} {member['email'] or '(둘러보기)':<32} {member['name']}")
    return 0


def _cmd_member_remove(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        workspace = _workspace_arg(conn, args.workspace_id)
        user = _find_user(conn, args.email, args.guest)
        workspaces.remove_member(conn, workspace["id"], user["id"])
    print(f"{user['email'] or '둘러보기 계정'} 을(를) {workspace['name']} 에서 뺐다. 계정은 남아 있다")
    return 0


def _enter_workspace(cfg: config.Config, flag: str | None) -> None:
    """영상을 만지는 명령이 일할 워크스페이스를 정한다 — `--workspace` 가 먼저, 없으면 `.env` 의 `SHORTS_WORKSPACE`.

    🔴 **없으면 거절한다.** 워크스페이스를 정하지 않은 연결은 0행만 보고 INSERT 가 거절된다(db/store.py) — 그 상태로
    돌리면 "영상이 없다" 는 거짓 답이 나온다. 하나뿐일 때 알아서 고르지도 않는다: 둘이 되는 날 조용히 틀린 곳에 쓴다.
    """
    raw = flag or cfg.workspace
    if not raw:
        raise accounts.AccountError(
            "어느 워크스페이스에서 할지 정해야 한다 — `sm --workspace <id> …` 또는 .env 의 SHORTS_WORKSPACE."
            " id 는 `sm workspace list` 에서 본다"
        )
    with store.connect(cfg.database_url) as conn:
        workspace = _workspace_arg(conn, raw)
    store.set_workspace(workspace["id"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sm", description="긴 영상 → 숏폼 클립 파이프라인")
    # 영상을 만지는 명령이 일할 곳. 하위 명령 **앞에** 적는다: `sm --workspace <id> source list`.
    parser.add_argument("--workspace", metavar="ID", help="일할 워크스페이스 id (없으면 .env 의 SHORTS_WORKSPACE)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="실행 전제(ffmpeg·Gemini·Postgres)가 갖춰졌는지 확인한다")
    sub.add_parser("serve", help="웹 서버를 띄운다 (API + 화면, 기본 127.0.0.1:8100)")
    sub.add_parser("models", help="쓸 수 있는 Gemini 모델을 나열한다")

    db = sub.add_parser("db", help="Postgres 스키마 관리")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("init", help="마이그레이션을 적용한다 (idempotent, 서버 기동 시에도 자동으로 된다)")
    db_sub.add_parser("status", help="스키마 버전과 테이블별 행 수를 본다")
    reset = db_sub.add_parser("reset", help="public 스키마를 통째로 지우고 다시 만든다 (되돌릴 수 없다)")
    reset.add_argument("--yes", action="store_true", help="삭제에 동의한다")

    user = sub.add_parser("user", help="계정 — 만들기 · 목록 · 재설정 링크 · 정지")
    user_sub = user.add_subparsers(dest="user_command", required=True)
    user_create = user_sub.add_parser("create", help="계정을 만든다 (비밀번호는 물어본다)")
    user_create.add_argument("email", nargs="?")
    user_create.add_argument("--name", help="표시 이름 (없으면 이메일의 앞부분)")
    user_create.add_argument("--guest", action="store_true", help="둘러보기 계정을 만든다 (서버에 하나, 이메일 · 비밀번호 없음)")
    user_sub.add_parser("list", help="전 계정과 소속")
    user_reset = user_sub.add_parser("reset-link", help="비밀번호 재설정 링크를 뽑는다 (60분 · 한 번)")
    user_reset.add_argument("email")
    for name, text in (("disable", "계정을 정지하고 세션을 끊는다"), ("enable", "정지를 푼다")):
        toggled = user_sub.add_parser(name, help=text)
        toggled.add_argument("email", nargs="?")
        toggled.add_argument("--guest", action="store_true", help="둘러보기 계정")

    workspace = sub.add_parser("workspace", help="워크스페이스 — 목록 · 만들기")
    workspace_sub = workspace.add_subparsers(dest="workspace_command", required=True)
    workspace_sub.add_parser("list", help="전 워크스페이스와 멤버 수")
    workspace_create = workspace_sub.add_parser("create", help="워크스페이스를 만든다")
    workspace_create.add_argument("name")
    workspace_create.add_argument("--owner", required=True, metavar="EMAIL", help="owner 가 될 계정")

    member = sub.add_parser("member", help="소속 — 넣기 · 목록 · 빼기")
    member_sub = member.add_subparsers(dest="member_command", required=True)
    member_add = member_sub.add_parser("add", help="계정을 워크스페이스에 넣는다")
    member_add.add_argument("workspace_id")
    member_add.add_argument("email", nargs="?")
    member_add.add_argument("role", nargs="?", choices=workspaces.ROLES)
    member_add.add_argument("--guest", action="store_true", help="둘러보기 계정을 viewer 로 넣는다")
    member_list = member_sub.add_parser("list", help="멤버와 역할")
    member_list.add_argument("workspace_id")
    member_remove = member_sub.add_parser("remove", help="계정을 워크스페이스에서 뺀다 (계정은 남는다)")
    member_remove.add_argument("workspace_id")
    member_remove.add_argument("email", nargs="?")
    member_remove.add_argument("--guest", action="store_true", help="둘러보기 계정")

    source = sub.add_parser("source", help="원본 영상 등록")
    source_sub = source.add_subparsers(dest="source_command", required=True)
    source_add = source_sub.add_parser("add", help="로컬 파일을 원본으로 등록한다")
    source_add.add_argument("path", help=f"SHORTS_SOURCE_DIR 하위 경로")
    source_add.add_argument("--title", required=True)
    source_add.add_argument("--type", default="LECTURE", choices=("LECTURE", "FILM"))
    source_add.add_argument("--origin", help="출처 URL/설명 — 권리 감사용, 나중엔 못 되찾는다")
    source_add.add_argument("--context", help="줄거리/강연 개요. rank 의 자립성 판단에 쓰인다")
    source_add.add_argument("--language", help="ko/en/ja/zh. 비우면 STT 가 자동 감지")
    source_sub.add_parser("list", help="등록된 원본 목록")

    chunk = sub.add_parser("chunk", help="처리할 조각 추출")
    chunk_sub = chunk.add_subparsers(dest="chunk_command", required=True)
    chunk_add = chunk_sub.add_parser("add", help="영상 전체를 분석용 조각으로 나눈다")
    chunk_add.add_argument("source_id", type=int)
    chunk_add.add_argument("--start", type=float, help="분석 시작 초 (기본: 0)")
    chunk_add.add_argument("--end", type=float, help="분석 끝 초 (기본: 영상 끝)")
    chunk_add.add_argument(
        "--replace", action="store_true",
        help="기존 조각과 그 아래(발화·구간·클립·run)를 전부 지우고 다시 나눈다",
    )
    chunk_list = chunk_sub.add_parser("list", help="청크 목록")
    chunk_list.add_argument("source_id", type=int, nargs="?")

    caption_parser = sub.add_parser("caption", help="유튜브 자막으로 대사 만들기 — 기본 경로 (tease §5-1)")
    caption_sub = caption_parser.add_subparsers(dest="caption_command", required=True)
    caption_run = caption_sub.add_parser("run", help="자막을 받아 쓰는 대사로 삼는다 (청크가 먼저. 음성 인식 대사는 그대로 남는다)")
    caption_run.add_argument("source_id", type=int)

    stt_parser = sub.add_parser("stt", help="음성 인식 — 자막이 없을 때 (문서 §4-[1])")
    stt_sub = stt_parser.add_subparsers(dest="stt_command", required=True)
    stt_run = stt_sub.add_parser("run", help="아직 안 들은 범위를 전사한다 (같은 오디오는 한 번뿐)")
    stt_run.add_argument("source_id", type=int)
    stt_run.add_argument("--model", help="whisper 모델 (기본: SHORTS_WHISPER_MODEL)")
    stt_run.add_argument("--prompt", help="도메인 어휘를 물려준다 (고유명사 교정용, 짧게)")
    stt_run.add_argument("--language", help="ko/en/ja/zh. 비우면 원본 설정, 원본도 없으면 자동 감지")
    stt_show = stt_sub.add_parser("show", help="전사 결과를 본다")
    stt_show.add_argument("chunk_id", type=int)
    stt_show.add_argument("--limit", type=int, default=20)

    seg = sub.add_parser("segment", help="주제 단위 구간 분할 (문서 §4-[3])")
    seg_sub = seg.add_subparsers(dest="segment_command", required=True)
    seg_run = seg_sub.add_parser("run", help="영상 전체를 주제 단위로 나눈다 (Gemini)")
    seg_run.add_argument("source_id", type=int)
    seg_run.add_argument("--force", action="store_true", help="기존 구간을 지우고 다시 한다")
    seg_list = seg_sub.add_parser("list", help="구간 목록")
    seg_list.add_argument("chunk_id", type=int)

    seg_add = seg_sub.add_parser("add", help="구간을 직접 만든다 (LLM 없이)")
    seg_add.add_argument("chunk_id", type=int)
    seg_add.add_argument("--from-utterance", type=int, required=True, dest="from_utterance")
    seg_add.add_argument("--to-utterance", type=int, required=True, dest="to_utterance")
    seg_add.add_argument("--summary", required=True)

    rank = sub.add_parser("rank", help="명장면 선정 (문서 §4-[5])")
    rank_sub = rank.add_subparsers(dest="rank_command", required=True)
    rank_run = rank_sub.add_parser("run", help="구간에 점수를 매긴다 (Gemini)")
    rank_run.add_argument("source_id", type=int)
    rank_run.add_argument("--criteria", help="기준 프롬프트 (§6-1 의 [가변] 부분)")
    rank_run.add_argument(
        "--concept", choices=concepts.KEYS, help="관리자 숏폼의 컨셉 — 브랜딩 · 바이럴 · 정보성 (tease §5-11)"
    )

    run_p = sub.add_parser("run", help="Run 관리")
    run_sub = run_p.add_subparsers(dest="run_command", required=True)
    run_create = run_sub.add_parser("create", help="rank 없이 빈 run 을 만든다 (수동 경로)")
    run_create.add_argument("source_id", type=int)

    clip = sub.add_parser("clip", help="클립")
    clip_sub = clip.add_subparsers(dest="clip_command", required=True)
    clip_add = clip_sub.add_parser("add", help="발화 범위로 클립을 직접 만든다")
    clip_add.add_argument("--run", type=int, required=True, dest="run_id")
    clip_add.add_argument("--segment", type=int, required=True, dest="segment_id")
    clip_add.add_argument("--from-utterance", type=int, required=True, dest="from_utterance")
    clip_add.add_argument("--to-utterance", type=int, required=True, dest="to_utterance")
    clip_sub.add_parser("list", help="클립 목록")

    render_p = sub.add_parser("render", help="9:16 리프레이밍 + 렌더 (문서 §4-[7])")
    render_p.add_argument("clip_id", type=int)
    render_p.add_argument("--force", action="store_true")
    render_p.add_argument("--no-subtitles", action="store_true", dest="no_subtitles",
                          help="자막 번인을 끈다 (기본: 켬 — 문서 §9-9)")

    answers_p = sub.add_parser("answers", help="시청자 질문 묶기 (update_plan M3)")
    answers_sub = answers_p.add_subparsers(dest="answers_command", required=True)
    agg = answers_sub.add_parser("aggregate", help="[집계] — 미분류 질문을 묶는다 (LLM 1회 + 임베딩)")
    agg.add_argument("source_id", type=int)
    agg_list = answers_sub.add_parser("list", help="클러스터와 수요를 본다")
    agg_list.add_argument("source_id", type=int)
    index_p = answers_sub.add_parser("index", help="구간 설명을 검색용으로 임베딩한다 (답하기가 자동으로도 한다 — 미리 채워둘 때 쓴다)")
    index_p.add_argument("source_id", type=int)
    ev = answers_sub.add_parser(
        "eval-cluster",
        help="data/questions.json 을 넣고 집계를 돌려 θ 를 튜닝한다 (🔴 실제 API 호출이 나간다)",
    )
    ev.add_argument("source_id", type=int)
    ev.add_argument("--theta", type=float, help="이번 실행에만 쓸 임계값 (기본: SHORTS_CLUSTER_THETA)")
    ev.add_argument("--keep", action="store_true",
                    help="끝나고 넣은 질문·클러스터를 지우지 않는다 (화면으로 확인할 때)")

    # 🔴 데모 리허설 도구(update_plan M9). 리허설은 같은 자리에서 여러 번 돌려야 하고,
    # 그러려면 매번 같은 출발점으로 되돌릴 수 있어야 한다.
    tease_p = sub.add_parser("tease", help="데모 리허설 도구 (준비 점검 · 질문 시드 · 초기화)")
    tease_sub = tease_p.add_subparsers(dest="tease_command", required=True)

    check_p = tease_sub.add_parser("check", help="스튜디오에서 보여줄 단계들의 전제가 갖춰졌는지 본다")
    check_p.add_argument("source_id", type=int)

    seed_p = tease_sub.add_parser("seed", help="질문을 미리 넣는다 (집계는 하지 않는다)")
    seed_p.add_argument("source_id", type=int)
    seed_p.add_argument("--file", default=None, help="질문 파일 (기본: data/questions.json)")
    seed_p.add_argument("--limit", type=int, default=None, help="앞에서 이만큼만")

    unseed_p = tease_sub.add_parser(
        "unseed", help="시드한 질문만 지운다 (진짜 시청자 질문은 남는다)")
    unseed_p.add_argument("source_id", type=int)

    reset_p = tease_sub.add_parser(
        "reset", help="질문·클러스터·답변·클립을 지운다 (영상 준비물은 남긴다)")
    reset_p.add_argument("source_id", type=int)
    reset_p.add_argument("--yes", action="store_true", help="확인 없이 지운다")

    args = parser.parse_args(argv)
    cfg = config.load()

    try:
        return _dispatch(parser, cfg, args)
    except (
        ingest.IngestError,
        ffmpeg.FfmpegError,
        gemini.GeminiError,
        stt.SttError,
        captions.CaptionError,
        transcripts.TranscriptError,
        segmentation.SegmentationError,
        ranking.RankingError,
        cutting.CuttingError,
        render.RenderError,
        store.SchemaError,
        store.SourceBusy,
        clusters.ClusterError,
        embeddings.EmbeddingError,
        accounts.AccountError,
    ) as exc:
        # 예상된 실패는 트레이스백 없이 한 줄로 알린다 — 사용자가 고칠 수 있는 종류다.
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    except psycopg.OperationalError as exc:
        # 거의 모든 명령이 DB 를 만진다. db 컨테이너가 안 떠 있을 때 트레이스백 대신 할 일을 알린다.
        # 🔴 exc 문자열에 URL 은 안 들어가지만 그래도 database_url 은 찍지 않는다.
        print(f"오류: {DB_DOWN_HINT} ({exc})", file=sys.stderr)
        return 1


def _data_file(name: str) -> Path:
    """레포 최상위 `data/` 의 파일. 데이터는 코드(backend/) 밖에 둔다.

    🔴 자리가 둘이다. 컨테이너에서는 이 파일이 /app/src/shorts_maker/cli/ 에 있고 Dockerfile 이
    data 를 /app/data 로 복사한다(parents[3]). 호스트에서는 backend/src/... 라서 한 칸 더 올라가야
    레포 최상위다(parents[4]). 컨테이너의 parents[4] 는 `/` 이고 `/data` 는 shorts-data 볼륨이라
    그쪽을 먼저 보면 안 된다 — 그래서 parents[3] 이 먼저다.
    """
    here = Path(__file__).resolve()
    for base in (here.parents[3], here.parents[4]):
        candidate = base / "data" / name
        if candidate.is_file():
            return candidate
    return here.parents[4] / "data" / name


EVAL_PATH = _data_file("questions.json")


def _cmd_answers_aggregate(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        result = clusters.aggregate(conn, cfg, args.source_id)
    print(f"미분류 {result['pending']}개 → 배정 {result['assigned']}개 · 새 클러스터 {result['newClusters']}개 (θ={result['theta']})")
    # 목록은 보여주기만 한다. 🔴 그 반환값을 그대로 쓰면 "묶을 게 없어서 0개" 일 때 집계가 성공했는데도
    # 종료 코드가 1이 된다 — 스크립트에서 실패로 읽힌다.
    _cmd_answers_list(cfg, args)
    return 0


def _cmd_answers_list(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        found = clusters.demand(conn, args.source_id)
        loose = clusters.unclustered(conn, args.source_id)
        if not found and not loose:
            print(f"source {args.source_id} 에 질문이 없다 — 스튜디오에서 댓글 · 채팅 질문을 가져오거나 `sm answers eval-cluster`")
            return 1
        for cluster in found:
            print(f"\n[{cluster['id']}] {cluster['canonical_text']}")
            print(f"     질문 {cluster['question_count']} · {cluster['status']}")
            for question in clusters.questions_of(conn, cluster["id"]):
                print(f"       {question['text']}")
        if loose:
            print(f"\n아직 안 묶인 질문 {len(loose)}개 — `sm answers aggregate {args.source_id}`")
            for question in loose:
                print(f"       {question['text']}")
    return 0


def _cmd_answers_index(cfg: config.Config, args) -> int:
    with store.connect(cfg.database_url) as conn:
        added = embeddings.index_segments(conn, cfg, args.source_id)
    print(f"구간 임베딩 {added}개 새로 만듦 (이미 있던 것은 건너뜀)")
    return 0


def _cmd_answers_eval(cfg: config.Config, args) -> int:
    """θ 튜닝. data/questions.json 을 넣고 집계한 뒤 "붙어야 할 것이 붙었나"를 표로 본다.

    🔴 실제 API 호출이 나간다(LLM 1회 + 임베딩). 그리고 기본값은 **끝나고 지운다** — 평가용
    질문이 진짜 시청자 질문과 섞이면 수요 순위가 거짓이 된다.
    """
    if not EVAL_PATH.is_file():
        print(f"오류: 평가 세트가 없다: {EVAL_PATH}", file=sys.stderr)
        return 1
    payload = json.loads(EVAL_PATH.read_text(encoding="utf-8"))
    rows = payload["questions"]
    if args.theta is not None:
        cfg = dataclasses.replace(cfg, cluster_theta=args.theta)

    with store.connect(cfg.database_url) as conn:
        if conn.execute("select 1 from sources where id = %s", (args.source_id,)).fetchone() is None:
            print(f"source {args.source_id} 없음", file=sys.stderr)
            return 1
        # 🔴 이 소스에 이미 진짜 질문이 있으면 집계가 그것도 함께 묶는다. 평가가 끝나면 원래대로
        # 되돌려야 한다 — 안 그러면 평가용 문장에 맞춰 지어진 대표 문장에 실제 질문이 남는다.
        before = {
            r["id"]: r["cluster_id"]
            for r in conn.execute(
                "select id, cluster_id from questions where source_id = %s", (args.source_id,)
            )
        }
        cluster_watermark = conn.execute(
            "select coalesce(max(id), 0) as m from question_clusters"
        ).fetchone()["m"]
        if before:
            print(f"⚠ 이 소스에 실제 질문 {len(before)}개가 있다 — 평가 뒤 원래 소속으로 되돌린다"
                  f"{' (--keep 이라 되돌리지 않는다)' if args.keep else ''}")
        inserted = []
        for index, row in enumerate(rows):
            got = conn.execute(
                "insert into questions (source_id, text, viewer_id) values (%s, %s, %s) returning id",
                (args.source_id, row["text"], f"eval-{index:03d}"),
            ).fetchone()["id"]
            inserted.append((got, row["group"]))
        conn.commit()

        result = clusters.aggregate(conn, cfg, args.source_id)
        placed = {
            r["id"]: r["cluster_id"]
            for r in conn.execute("select id, cluster_id from questions where id = any(%s)",
                                  ([qid for qid, _ in inserted],))
        }
        names = {
            r["id"]: r["canonical_text"]
            for r in conn.execute("select id, canonical_text from question_clusters where source_id = %s",
                                  (args.source_id,))
        }

        groups: dict[str, list[int | None]] = {}
        for (qid, group) in inserted:
            groups.setdefault(group, []).append(placed.get(qid))

        print(f"\nθ={cfg.cluster_theta} · 질문 {len(rows)} → 클러스터 {result['newClusters']}개\n")
        print(f"{'기대 그룹':<12} {'뭉침':<6} 배정된 클러스터")
        split = merged = 0
        cluster_to_groups: dict[int, set[str]] = {}
        for group, cluster_ids in sorted(groups.items()):
            unique = {c for c in cluster_ids if c is not None}
            for cid in unique:
                cluster_to_groups.setdefault(cid, set()).add(group)
            mark = "OK" if len(unique) == 1 else f"쪼개짐{len(unique)}"
            if len(unique) != 1:
                split += 1
            labels = " / ".join(f"[{cid}] {names.get(cid, '?')[:24]}" for cid in sorted(unique))
            print(f"{group:<12} {mark:<6} {labels}")
        for cid, owners in sorted(cluster_to_groups.items()):
            if len(owners) > 1:
                merged += 1
                print(f"\n🔴 [{cid}] {names.get(cid, '?')} ← 서로 다른 그룹이 섞였다: {', '.join(sorted(owners))}")
        print(f"\n쪼개진 그룹 {split} · 섞인 클러스터 {merged}  (둘 다 0 이면 이 θ 가 맞다)")

        if not args.keep:
            # 순서가 중요하다: 질문 삭제 → 클러스터 삭제 → 소속 복원.
            # 클러스터를 지우면 남은 질문의 cluster_id 가 null 이 되므로(on delete set null)
            # 복원을 먼저 하면 그게 도로 지워진다.
            conn.execute("delete from questions where id = any(%s)", ([qid for qid, _ in inserted],))
            conn.execute(
                """delete from question_clusters where id > %s and source_id = %s and status = 'OPEN'""",
                (cluster_watermark, args.source_id),
            )
            for question_id, cluster_id in before.items():
                conn.execute(
                    "update questions set cluster_id = %s where id = %s", (cluster_id, question_id)
                )
            conn.commit()
            after = conn.execute(
                "select count(*) as n from questions where source_id = %s", (args.source_id,)
            ).fetchone()["n"]
            print(f"평가용 질문과 이번에 만든 클러스터를 지웠다 (남은 질문 {after}개 = 원래 {len(before)}개). 남기려면 --keep")
    return 0


def _dispatch(parser: argparse.ArgumentParser, cfg: config.Config, args) -> int:
    if args.command == "doctor":
        return doctor.run(cfg)
    if args.command == "models":
        rows = gemini.model_catalog(cfg)
        print(f"generateContent 가능한 모델 {len(rows)}개 · 현재 설정: {cfg.gemini_model}\n")
        for row in rows:
            mark = " ←현재" if row["id"] == cfg.gemini_model else ""
            limits = f"in {row['input_limit'] or '-'} / out {row['output_limit'] or '-'}"
            print(f"  {row['id']:<42} {limits:<24} {row['label']}{mark}")
        if cfg.gemini_model not in {r["id"] for r in rows}:
            print(f"\n⚠ 설정된 {cfg.gemini_model} 은 목록에 없다 — SHORTS_GEMINI_MODEL 을 위에서 고른다")
        return 0
    if args.command == "serve":
        from ..http import server

        server.serve()
        return 0
    if args.command == "db":
        if args.db_command == "init":
            return _cmd_db_init(cfg)
        if args.db_command == "status":
            return _cmd_db_status(cfg)
        if args.db_command == "reset":
            return _cmd_db_reset(cfg, args.yes)
    if args.command == "user":
        if args.user_command == "create":
            return _cmd_user_create(cfg, args)
        if args.user_command == "list":
            return _cmd_user_list(cfg)
        if args.user_command == "reset-link":
            return _cmd_user_reset_link(cfg, args)
        if args.user_command in ("disable", "enable"):
            return _cmd_user_disable(cfg, args, disabled=args.user_command == "disable")
    if args.command == "workspace":
        if args.workspace_command == "list":
            return _cmd_workspace_list(cfg)
        if args.workspace_command == "create":
            return _cmd_workspace_create(cfg, args)
    if args.command == "member":
        if args.member_command == "add":
            return _cmd_member_add(cfg, args)
        if args.member_command == "list":
            return _cmd_member_list(cfg, args)
        if args.member_command == "remove":
            return _cmd_member_remove(cfg, args)
    # 🔴 여기부터는 워크스페이스 안의 데이터를 만지는 명령이다. 위의 것들(doctor · models · serve · db · 계정 쪽)은
    # 워크스페이스가 없거나(027 이전의 DB) 필요 없는 명령이라 이보다 앞에 있다.
    _enter_workspace(cfg, args.workspace)
    if args.command == "source":
        if args.source_command == "add":
            return _cmd_source_add(cfg, args)
        if args.source_command == "list":
            return _cmd_source_list(cfg)
    if args.command == "segment":
        if args.segment_command == "run":
            return _cmd_segment_run(cfg, args)
        if args.segment_command == "list":
            return _cmd_segment_list(cfg, args)
        if args.segment_command == "add":
            return _cmd_segment_add(cfg, args)
    if args.command == "rank" and args.rank_command == "run":
        return _cmd_rank_run(cfg, args)
    if args.command == "run" and args.run_command == "create":
        return _cmd_run_create(cfg, args)
    if args.command == "clip":
        if args.clip_command == "add":
            return _cmd_clip_add(cfg, args)
        if args.clip_command == "list":
            return _cmd_clip_list(cfg, args)
    if args.command == "answers":
        if args.answers_command == "aggregate":
            return _cmd_answers_aggregate(cfg, args)
        if args.answers_command == "list":
            return _cmd_answers_list(cfg, args)
        if args.answers_command == "index":
            return _cmd_answers_index(cfg, args)
        if args.answers_command == "eval-cluster":
            return _cmd_answers_eval(cfg, args)
    if args.command == "tease":
        if args.tease_command == "check":
            return _cmd_tease_check(cfg, args)
        if args.tease_command == "seed":
            return _cmd_tease_seed(cfg, args)
        if args.tease_command == "unseed":
            return _cmd_tease_unseed(cfg, args)
        if args.tease_command == "reset":
            return _cmd_tease_reset(cfg, args)
    if args.command == "render":
        return _cmd_render(cfg, args)
    if args.command == "caption":
        if args.caption_command == "run":
            return _cmd_caption_run(cfg, args)
    if args.command == "stt":
        if args.stt_command == "run":
            return _cmd_stt_run(cfg, args)
        if args.stt_command == "show":
            return _cmd_stt_show(cfg, args)
    if args.command == "chunk":
        if args.chunk_command == "add":
            return _cmd_chunk_add(cfg, args)
        if args.chunk_command == "list":
            return _cmd_chunk_list(cfg, args.source_id)

    parser.error(f"알 수 없는 명령: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
