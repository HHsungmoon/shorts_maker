"""스키마 제약이 실제로 막는지 검증한다.

컬럼을 두는 것과 제약이 거는 것은 다르다. 문서 §5 의 "첫날에 반드시 넣을 것"은
코드가 실수해도 DB 가 막아야 의미가 있으므로, 그 방어선을 여기서 고정한다.

진짜 Postgres 의 `shorts_test` DB 를 쓴다(tests/support.py). 서버가 없으면 전부 skip 된다.
🔴 Postgres 는 문장 하나가 실패하면 **트랜잭션 전체가 abort** 된다 — 그 뒤의 문장은 전부
`InFailedSqlTransaction` 으로 튄다. 그래서 실패를 기대하는 문장은 `expect_integrity_error` 로
감싸 rollback 까지 한 번에 한다. `assertRaises` 를 직접 쓰면 다음 문장이 엉뚱한 예외로 죽는다.
"""

import unittest
import uuid

import psycopg
from psycopg.types.json import Jsonb

from shorts_maker.db import store

from ..support import DbTestCase


class SchemaTestCase(DbTestCase):
    def expect_integrity_error(self, sql: str, params=()) -> None:
        """제약 위반을 기대하는 문장. 실패 뒤 트랜잭션을 되돌려 같은 연결을 계속 쓸 수 있게 한다."""
        with self.assertRaises(psycopg.errors.IntegrityError):
            self.conn.execute(sql, params)
        self.conn.rollback()

    def insert_source(self, **overrides) -> int:
        values = {
            "title": "테스트 강연",
            "content_type": "LECTURE",
            "path": "work/sources/a.mp4",
            "fingerprint": "sha256:aaa",
        }
        values.update(overrides)
        columns = ", ".join(values)
        placeholders = ", ".join("%s" for _ in values)
        return self.conn.execute(
            f"insert into sources ({columns}) values ({placeholders}) returning id", tuple(values.values())
        ).fetchone()["id"]

    def insert_chain(self) -> tuple[int, int, int, int]:
        source_id = self.insert_source()
        chunk_id = self.conn.execute(
            "insert into chunks (source_id, idx, start_sec, end_sec, path) values (%s, 0, 0, 1800, 'c.mp4')"
            " returning id",
            (source_id,),
        ).fetchone()["id"]
        segment_id = self.conn.execute(
            "insert into segments (chunk_id, idx, start_sec, end_sec,"
            " start_utterance_idx, end_utterance_idx) values (%s, 0, 0, 300, 0, 12) returning id",
            (chunk_id,),
        ).fetchone()["id"]
        run_id = self.conn.execute(
            "insert into runs (source_id) values (%s) returning id", (source_id,)
        ).fetchone()["id"]
        return source_id, chunk_id, segment_id, run_id

    def insert_clip(self, run_id: int, segment_id: int, start: float = 10, end: float = 45) -> int:
        return self.conn.execute(
            "insert into clips (run_id, segment_id, start_sec, end_sec) values (%s, %s, %s, %s) returning id",
            (run_id, segment_id, start, end),
        ).fetchone()["id"]

    def insert_cluster(self, source_id: int, text: str = "왜 그런가요?") -> int:
        return self.conn.execute(
            "insert into question_clusters (source_id, canonical_text) values (%s, %s) returning id",
            (source_id, text),
        ).fetchone()["id"]

    def insert_question(self, source_id: int, text: str = "이건 왜죠?", viewer_id: str = "v1", cluster_id=None) -> int:
        return self.conn.execute(
            "insert into questions (source_id, text, viewer_id, cluster_id) values (%s, %s, %s, %s) returning id",
            (source_id, text, viewer_id, cluster_id),
        ).fetchone()["id"]


class ApplySchemaTest(SchemaTestCase):
    def test_apply_schema_is_idempotent(self):
        # 기동 때마다 apply_schema 가 돈다. 최신 DB 에 다시 돌려도 아무것도 바꾸면 안 된다.
        # 🔴 관리 연결로 돈다 — 실제 기동(server.serve)과 `sm db init` 이 그렇게 부른다. 앱 역할은 DDL 을 못 한다.
        self.insert_source()
        self.conn.commit()
        with store.admin(self.url) as admin:
            before = store.existing_tables(admin)
            self.assertEqual(store.apply_schema(admin), store.SCHEMA_VERSION)
            self.assertEqual(store.apply_schema(admin), store.SCHEMA_VERSION)
            self.assertEqual(store.existing_tables(admin), before)
            self.assertEqual(store.schema_version(admin), store.SCHEMA_VERSION)
            self.assertEqual(store.row_counts(admin)["sources"], 1)
            versions = admin.execute("select count(*) as n from schema_version").fetchone()["n"]
            self.assertEqual(versions, len(store.migration_files()))

    def test_tables_constant_matches_the_database(self):
        # `sm db status` 와 테스트의 truncate 가 TABLES 를 돈다. 새 테이블을 만들고 여기 안 넣으면
        # 집계에서 빠지고 테스트 사이에 행이 새어 다닌다.
        self.assertEqual(set(store.TABLES), set(store.existing_tables(self.conn)) - {"schema_version"})


class ContentTypeTest(SchemaTestCase):
    def test_accepts_known_types(self):
        self.insert_source(content_type="LECTURE", fingerprint="sha256:1")
        self.insert_source(content_type="FILM", fingerprint="sha256:2")

    def test_rejects_unknown_type(self):
        self.expect_integrity_error(
            "insert into sources (title, content_type, path, fingerprint) values ('t', 'PODCAST', 'p', 'sha256:3')"
        )


class FingerprintTest(SchemaTestCase):
    def test_rejects_duplicate_fingerprint(self):
        self.insert_source(fingerprint="sha256:same")
        self.expect_integrity_error(
            "insert into sources (title, content_type, path, fingerprint) values ('t', 'LECTURE', 'p', 'sha256:same')"
        )


class ExcludedByTest(SchemaTestCase):
    SQL = (
        "insert into segments (chunk_id, idx, start_sec, end_sec, excluded_by,"
        " start_utterance_idx, end_utterance_idx) values (%s, 1, 300, 600, %s, 13, 20)"
    )

    def test_allows_null_and_known_values(self):
        _, chunk_id, _, _ = self.insert_chain()
        for idx, value in enumerate((None, "human", "auto")):
            with self.subTest(value=value):
                self.conn.execute(
                    "insert into segments (chunk_id, idx, start_sec, end_sec, excluded_by,"
                    " start_utterance_idx, end_utterance_idx) values (%s, %s, 300, 600, %s, 13, 20)",
                    (chunk_id, idx + 1, value),
                )

    def test_rejects_empty_string(self):
        # 문서 §5 가 명시적으로 경고한 실패 방식 — 빈 문자열로 사람/자동을 구분하면 안 된다.
        _, chunk_id, _, _ = self.insert_chain()
        self.expect_integrity_error(self.SQL, (chunk_id, ""))


class CriteriaPromptTest(SchemaTestCase):
    def test_allows_null(self):
        source_id = self.insert_source()
        self.conn.execute("insert into runs (source_id, criteria_prompt) values (%s, null)", (source_id,))

    def test_rejects_blank(self):
        # §6-3: 빈 지시문을 남기면 모델이 그걸 해석한다. 저장 단계에서 막는다.
        source_id = self.insert_source()
        self.conn.commit()  # rollback 이 source 까지 되돌리지 않게 먼저 굳힌다
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                self.expect_integrity_error(
                    "insert into runs (source_id, criteria_prompt) values (%s, %s)", (source_id, blank)
                )


class TimeRangeTest(SchemaTestCase):
    def test_rejects_non_positive_duration(self):
        _, chunk_id, _, _ = self.insert_chain()
        self.conn.commit()
        for start, end in ((300, 300), (300, 100)):
            with self.subTest(start=start, end=end):
                self.expect_integrity_error(
                    "insert into segments (chunk_id, idx, start_sec, end_sec,"
                    " start_utterance_idx, end_utterance_idx) values (%s, 9, %s, %s, 0, 1)",
                    (chunk_id, start, end),
                )


class SegmentRangeTest(SchemaTestCase):
    def test_rejects_reversed_utterance_range(self):
        _, chunk_id, _, _ = self.insert_chain()
        self.expect_integrity_error(
            "insert into segments (chunk_id, idx, start_sec, end_sec,"
            " start_utterance_idx, end_utterance_idx) values (%s, 5, 0, 10, 9, 3)",
            (chunk_id,),
        )

    def test_requires_utterance_range(self):
        # 발화 범위 없는 세그먼트는 [6] 이 초를 되찾을 근거가 없다 — 만들어지면 안 된다.
        _, chunk_id, _, _ = self.insert_chain()
        self.expect_integrity_error(
            "insert into segments (chunk_id, idx, start_sec, end_sec) values (%s, 6, 0, 10)",
            (chunk_id,),
        )


class StageCallTest(SchemaTestCase):
    STAGES = (
        "ping", "chunk", "stt", "segment", "describe", "overview", "rank", "cut", "render",
        "caption", "embed", "retrieve", "cluster", "judge", "classify", "locate", "download", "preview",
        "upload", "livechat", "comment", "reply", "reaction", "analytics", "scenes", "focus", "copy",
        "idea",
    )

    def test_rejects_unknown_stage(self):
        # 오타 난 stage 는 비용 집계를 조용히 쪼갠다.
        self.expect_integrity_error(
            "insert into stage_calls (stage, model) values ('ranking', 'gemini-flash-latest')"
        )

    def test_accepts_every_known_stage(self):
        # CLIPQ 로 늘어난 단계(caption·embed·retrieve·cluster·judge·classify·download·preview)까지
        # 전부 CHECK 에 있어야 한다. 하나라도 빠지면 그 단계의 기록이 통째로 실패한다.
        source_id = self.insert_source()
        for stage in self.STAGES:
            with self.subTest(stage=stage):
                self.conn.execute(
                    "insert into stage_calls (source_id, stage, latency_ms) values (%s, %s, 1)", (source_id, stage)
                )
        self.assertEqual(store.row_counts(self.conn)["stage_calls"], len(self.STAGES))

    def test_allows_call_without_run_or_segment(self):
        # [3] 주제 분할은 run 이 생기기 전에 돌고 segment 도 아직 없다.
        source_id = self.insert_source()
        self.conn.execute(
            "insert into stage_calls (source_id, stage, model) values (%s, 'segment', 'gemini-flash-latest')",
            (source_id,),
        )

    def test_allows_non_llm_stage_without_model(self):
        # stt/render 는 LLM 이 아니다 — 이 행이 들어가야 §9-8 의 소요 시간 실측이 가능하다.
        source_id = self.insert_source()
        for stage in ("stt", "chunk", "render"):
            with self.subTest(stage=stage):
                self.conn.execute(
                    "insert into stage_calls (source_id, stage, latency_ms) values (%s, %s, 1234)",
                    (source_id, stage),
                )
        rows = self.conn.execute("select count(*) as n from stage_calls where model is null").fetchone()
        self.assertEqual(rows["n"], 3)

    def test_params_round_trip_as_a_dict(self):
        # jsonb 는 문자열이 아니라 dict 로 넣고 dict 로 읽는다. json.dumps 문자열을 넣으면
        # 따옴표에 싸인 문자열 하나가 저장돼 재현 파라미터를 못 읽는다.
        source_id = self.insert_source()
        self.conn.execute(
            "insert into stage_calls (source_id, stage, params) values (%s, 'stt', %s)",
            (source_id, Jsonb({"vad": True, "initial_prompt": "강연"})),
        )
        row = self.conn.execute("select params from stage_calls").fetchone()
        self.assertEqual(row["params"], {"vad": True, "initial_prompt": "강연"})

    def test_survives_source_deletion(self):
        # 소스를 지워도 비용 이력은 남아야 한다(on delete set null).
        source_id = self.insert_source()
        self.conn.execute(
            "insert into stage_calls (source_id, stage, model) values (%s, 'rank', 'gemini-flash-latest')",
            (source_id,),
        )
        self.conn.execute("delete from sources where id = %s", (source_id,))
        row = self.conn.execute("select source_id, stage from stage_calls").fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["source_id"])


class CascadeTest(SchemaTestCase):
    def test_deleting_source_removes_pipeline_rows(self):
        source_id, _, segment_id, run_id = self.insert_chain()
        self.insert_clip(run_id, segment_id)
        self.conn.execute("delete from sources where id = %s", (source_id,))
        counts = store.row_counts(self.conn)
        for table in ("chunks", "segments", "runs", "clips"):
            with self.subTest(table=table):
                self.assertEqual(counts[table], 0)

    def test_foreign_keys_are_enforced(self):
        # SQLite 시절엔 pragma 를 빼먹으면 조용히 통과했다. Postgres 는 항상 걸지만, 그래도 고정해 둔다.
        self.expect_integrity_error(
            "insert into chunks (source_id, idx, start_sec, end_sec, path) values (9999, 0, 0, 10, 'x.mp4')"
        )


class ClipReviewTest(SchemaTestCase):
    def test_rejects_unknown_verdict(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clip_reviews (clip_id, verdict) values (%s, 'MAYBE')", (clip_id,)
        )

    def test_reviewer_defaults_to_human_and_accepts_llm(self):
        # judge(tease §5-7)의 판정도 같은 테이블에 쌓인다. 사람 판정과 구분되지 않으면 정확도를 못 잰다.
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.conn.execute("insert into clip_reviews (clip_id, verdict) values (%s, 'OK')", (clip_id,))
        self.conn.execute("insert into clip_reviews (clip_id, verdict, reviewer) values (%s, 'NG', 'llm')", (clip_id,))
        rows = self.conn.execute("select reviewer from clip_reviews order by id").fetchall()
        self.assertEqual([r["reviewer"] for r in rows], ["human", "llm"])

    def test_rejects_unknown_reviewer(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clip_reviews (clip_id, verdict, reviewer) values (%s, 'OK', 'bot')", (clip_id,)
        )


class ClipUniquenessTest(SchemaTestCase):
    def test_rejects_a_second_clip_for_the_same_segment_in_one_run(self):
        # 버튼을 두 번 누르면 조용히 중복이 쌓이고 어느 게 최신인지 알 수 없게 된다.
        _, _, segment_id, run_id = self.insert_chain()
        self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clips (run_id, segment_id, start_sec, end_sec) values (%s, %s, 20, 60)",
            (run_id, segment_id),
        )

    def test_allows_the_same_segment_in_a_different_run(self):
        # 기준을 바꿔 다시 돌린 Run 은 같은 구간을 다시 뽑을 수 있어야 한다(§6-2).
        source_id, _, segment_id, run_id = self.insert_chain()
        other_run = self.conn.execute(
            "insert into runs (source_id) values (%s) returning id", (source_id,)
        ).fetchone()["id"]
        for rid in (run_id, other_run):
            self.insert_clip(rid, segment_id)


class ClipPartTest(SchemaTestCase):
    """조합 클립의 조각(tease §5-6). 단일 컷도 part 1개다."""

    def _insert_part(self, clip_id: int, ordinal: int) -> None:
        self.conn.execute(
            "insert into clip_parts (clip_id, ordinal, start_sec, end_sec, start_utterance_idx, end_utterance_idx)"
            " values (%s, %s, 0, 5, 0, 1)",
            (clip_id, ordinal),
        )

    def test_rejects_a_duplicate_ordinal_in_one_clip(self):
        # ordinal 이 겹치면 이어붙이는 순서가 정해지지 않는다.
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self._insert_part(clip_id, 0)
        self.expect_integrity_error(
            "insert into clip_parts (clip_id, ordinal, start_sec, end_sec, start_utterance_idx, end_utterance_idx)"
            " values (%s, 0, 5, 10, 2, 3)",
            (clip_id,),
        )

    def test_parts_go_with_their_clip(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self._insert_part(clip_id, 0)
        self._insert_part(clip_id, 1)
        self.conn.execute("delete from clips where id = %s", (clip_id,))
        self.assertEqual(store.row_counts(self.conn)["clip_parts"], 0)


class QuestionTest(SchemaTestCase):
    """시청자 질문(tease §3-1)과 클러스터(§3-2)."""

    def test_rejects_blank_question_text(self):
        # 빈 질문은 묶을 것도 답할 것도 없는데 목록엔 한 줄 차지한다.
        source_id = self.insert_source()
        self.conn.commit()
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                self.expect_integrity_error(
                    "insert into questions (source_id, text, viewer_id) values (%s, %s, 'v1')", (source_id, blank)
                )

    def test_rejects_blank_canonical_text(self):
        # 대표 문장이 runs.criteria_prompt 로 들어간다 — 비면 rank 가 아무 기준도 없이 돈다.
        source_id = self.insert_source()
        self.conn.commit()
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                self.expect_integrity_error(
                    "insert into question_clusters (source_id, canonical_text) values (%s, %s)", (source_id, blank)
                )

    def test_cluster_status_is_one_of_the_transition_table(self):
        # update_plan §2-3 의 상태 전이표. 여기 없는 값이 들어가면 화면의 칸반이 그 행을 잃는다.
        source_id = self.insert_source()
        for status in ("OPEN", "IN_PROGRESS", "REVIEW", "DECLINED", "UNANSWERABLE"):
            with self.subTest(status=status):
                self.conn.execute(
                    "insert into question_clusters (source_id, canonical_text, status) values (%s, 'q', %s)",
                    (source_id, status),
                )
        self.conn.commit()
        # 'PUBLISHED' 는 025 가 CHECK 에서 뺐다(우리 페이지 발행을 걷어냈다 — update_plan D17).
        # 🔴 CHECK 에만 남아 있으면 그 값으로 들어간 행은 전이 표에 없어 영영 빠져나오지 못한다.
        for status in ("DONE", "PUBLISHED"):
            with self.subTest(refused=status):
                self.expect_integrity_error(
                    "insert into question_clusters (source_id, canonical_text, status) values (%s, 'q', %s)",
                    (source_id, status),
                )

    def test_deleting_a_cluster_orphans_its_questions_but_keeps_them(self):
        # 재집계는 클러스터를 지우고 다시 묶는다. 그때 시청자 원문이 같이 사라지면 안 된다.
        source_id = self.insert_source()
        cluster_id = self.insert_cluster(source_id)
        question_id = self.insert_question(source_id, cluster_id=cluster_id)
        self.conn.execute("delete from question_clusters where id = %s", (cluster_id,))
        row = self.conn.execute("select cluster_id from questions where id = %s", (question_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["cluster_id"])


class EmbeddingTest(SchemaTestCase):
    """질문 묶기와 구간 검색이 공유하는 벡터 저장소(tease §5-3)."""

    VECTOR = b"\x00\x00\x80\x3f" * 4  # float32 1.0 x 4, little-endian

    def _insert(self, kind: str, ref_id: int, model: str) -> None:
        self.conn.execute(
            "insert into embeddings (kind, ref_id, model, dim, vector) values (%s, %s, %s, 4, %s)",
            (kind, ref_id, model, self.VECTOR),
        )

    def test_one_vector_per_target_and_model(self):
        # 같은 대상·같은 모델에 벡터가 둘이면 검색이 어느 걸 쓸지 정해지지 않는다. 모델을 바꾸면 새 행.
        self._insert("segment", 1, "text-embedding-004")
        self._insert("segment", 1, "gemini-embedding-001")
        self._insert("question", 1, "text-embedding-004")
        self.conn.commit()
        self.expect_integrity_error(
            "insert into embeddings (kind, ref_id, model, dim, vector) values ('segment', 1, 'text-embedding-004', 4, %s)",
            (self.VECTOR,),
        )

    def test_rejects_unknown_kind(self):
        # 없는 종류는 앞으로도 생기지 않을 이름으로 둔다. ('clip' 은 008 에서 정식 종류가 됐다가 025 에서
        # 다시 빠졌다 — 그 경계는 아래 테스트가 따로 본다.)
        self.expect_integrity_error(
            "insert into embeddings (kind, ref_id, model, dim, vector) values ('podcast', 1, 'm', 4, %s)",
            (self.VECTOR,),
        )

    def test_the_clip_kind_is_closed_again(self):
        # 발행 숏폼의 대사 벡터(update_plan D13)는 질문을 남긴 시청자에게 숏폼을 추천하려던 것이다.
        # 읽는 곳(answers/suggest.py)을 2026-11-30 에 지웠고 025 가 CHECK 를 되돌렸다 — 쓰는 곳 없는 종류를
        # 열어 두면 누가 채운 행이 아무도 안 읽는 채로 쌓인다.
        self.expect_integrity_error(
            "insert into embeddings (kind, ref_id, model, dim, vector) values ('clip', 1, 'm', 4, %s)",
            (self.VECTOR,),
        )

    def test_the_three_kinds_in_use_are_accepted(self):
        for ref_id, kind in enumerate(("segment", "question", "cluster"), start=1):
            with self.subTest(kind=kind):
                self._insert(kind, ref_id, "m")
        self.conn.commit()

    def test_vector_bytes_round_trip(self):
        # bytea 는 bytes 그대로 넣고 그대로 나온다 — numpy.frombuffer 가 이걸 전제한다.
        self._insert("cluster", 7, "m")
        row = self.conn.execute("select vector from embeddings").fetchone()
        self.assertEqual(bytes(row["vector"]), self.VECTOR)


class ViewerSideGoneTest(SchemaTestCase):
    """🔴 시청자 쪽이 DB 에 남긴 것이 없다(025, update_plan D17).

    워크스페이스 격리(026 · 027)는 "이 행은 누구의 것인가" 를 전 테이블에 묻는다. 익명 시청자의 좋아요 · 이벤트와
    우리 페이지 발행 표시는 그 질문에 답이 없어서 먼저 치웠다. 여기서 지키는 건 **되살아나지 않는다**다 —
    새 마이그레이션이 같은 이름을 다시 만들면 이 테스트가 그 이유를 묻는다.
    """

    def columns(self, table: str) -> set[str]:
        rows = self.conn.execute(
            "select column_name from information_schema.columns"
            " where table_schema = 'public' and table_name = %s",
            (table,),
        ).fetchall()
        return {r["column_name"] for r in rows}

    def test_the_two_viewer_tables_are_gone(self):
        existing = set(store.existing_tables(self.conn))
        for table in ("viewer_events", "question_likes"):
            with self.subTest(table=table):
                self.assertNotIn(table, existing)
                self.assertNotIn(table, store.TABLES)

    def test_the_two_publish_columns_are_gone(self):
        self.assertNotIn("published", self.columns("sources"))
        self.assertNotIn("published_at", self.columns("clips"))

    def test_what_was_kept_on_purpose_is_still_there(self):
        # 025 의 꼬리 주석 "남기는 것". 지운 것과 이름이 비슷해 다음 정리 때 같이 쓸려 나가기 쉽다.
        # · source_comments.published_at 은 유튜브 댓글이 쓰인 시각이다(우리 발행과 무관)
        # · questions.viewer_id 는 댓글 · 채팅 작성자의 해시로 "같은 사람" 을 센다
        # · questions.origin 의 'page' 는 예전에 우리 페이지에서 받은 질문과 CLI 시드가 쓴다
        self.assertIn("published_at", self.columns("source_comments"))
        self.assertIn("viewer_id", self.columns("questions"))
        source_id = self.insert_source()
        question_id = self.insert_question(source_id)
        row = self.conn.execute("select origin from questions where id = %s", (question_id,)).fetchone()
        self.assertEqual(row["origin"], "page")


class YoutubeUploadTest(SchemaTestCase):
    """유튜브 업로드(마이그레이션 013, tease §7-5)."""

    def test_only_one_channel_can_be_connected_per_workspace(self):
        # 🔴 둘이 연결돼 있으면 "어디로 올라가나" 가 화면마다 달라진다. 027 부터는 워크스페이스마다 하나다
        # (기본 키가 workspace_id) — 다른 워크스페이스가 자기 채널을 갖는 것은 tests/db/test_workspace_scope.py 가 본다.
        self.conn.execute("insert into youtube_channel (refresh_token, scopes) values ('r', 's')")
        self.conn.commit()
        self.expect_integrity_error("insert into youtube_channel (refresh_token, scopes) values ('r2', 's')")

    def test_rejects_unknown_privacy(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clip_uploads (clip_id, title, privacy) values (%s, 't', 'friends')", (clip_id,)
        )

    def test_rejects_unknown_status(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clip_uploads (clip_id, title, privacy, status) values (%s, 't', 'private', 'SENT')", (clip_id,)
        )

    def test_done_needs_the_video_id(self):
        # 올라갔다고 적었는데 어디인지 모르면 그 영상을 다시 찾을 길이 없다.
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.expect_integrity_error(
            "insert into clip_uploads (clip_id, title, privacy, status) values (%s, 't', 'private', 'DONE')", (clip_id,)
        )

    def test_deleting_the_clip_keeps_the_upload_record(self):
        _, _, segment_id, run_id = self.insert_chain()
        clip_id = self.insert_clip(run_id, segment_id)
        self.conn.execute(
            "insert into clip_uploads (clip_id, title, privacy, status, youtube_video_id)"
            " values (%s, 't', 'public', 'DONE', 'vid')", (clip_id,)
        )
        self.conn.execute("delete from clips where id = %s", (clip_id,))
        row = self.conn.execute("select clip_id, youtube_video_id from clip_uploads").fetchone()
        self.assertEqual((row["clip_id"], row["youtube_video_id"]), (None, "vid"))

class QuestionOriginTest(SchemaTestCase):
    """질문의 출처(마이그레이션 014, tease §3-5)."""

    def test_page_questions_need_no_external_id(self):
        source_id = self.insert_source()
        question_id = self.insert_question(source_id)
        row = self.conn.execute("select origin, external_id from questions where id = %s", (question_id,)).fetchone()
        self.assertEqual((row["origin"], row["external_id"]), ("page", None))

    def test_a_chat_question_must_carry_its_message_id(self):
        source_id = self.insert_source()
        self.expect_integrity_error(
            "insert into questions (source_id, text, viewer_id, origin) values (%s, '질문?', 'yt:1', 'live_chat')",
            (source_id,),
        )

    def test_the_same_chat_message_cannot_land_twice(self):
        # 🔴 [가져오기] 를 두 번 누르면 같은 질문이 둘이 되어 "2명이 궁금해함" 으로 부풀려진다.
        source_id = self.insert_source()
        sql = ("insert into questions (source_id, text, viewer_id, origin, external_id)"
               " values (%s, '질문?', 'yt:1', 'live_chat', 'm1')")
        self.conn.execute(sql, (source_id,))
        self.expect_integrity_error(sql, (source_id,))

    def test_unknown_origin_is_refused(self):
        # comment 는 016 에서 들어왔다(유튜브 댓글).
        source_id = self.insert_source()
        self.expect_integrity_error(
            "insert into questions (source_id, text, viewer_id, origin, external_id)"
            " values (%s, '질문?', 'v', 'email', 'e1')",
            (source_id,),
        )

    def test_a_comment_question_carries_its_comment_id(self):
        source_id = self.insert_source()
        self.conn.execute(
            "insert into questions (source_id, text, viewer_id, origin, external_id)"
            " values (%s, '질문?', 'yt:1', 'comment', 'c1')",
            (source_id,),
        )
        self.expect_integrity_error(
            "insert into questions (source_id, text, viewer_id, origin) values (%s, '질문?', 'yt:1', 'comment')",
            (source_id,),
        )


class TranscriptTablesTest(SchemaTestCase):
    """두 대사 보관(마이그레이션 015, tease §5-1)."""

    def test_unknown_origin_is_refused(self):
        source_id = self.insert_source()
        self.expect_integrity_error(
            "insert into transcripts (source_id, origin, start_sec, end_sec, text) values (%s, 'manual', 0, 1, '말')",
            (source_id,),
        )

    def test_a_line_must_have_a_length(self):
        source_id = self.insert_source()
        self.expect_integrity_error(
            "insert into transcripts (source_id, origin, start_sec, end_sec, text) values (%s, 'youtube', 3, 3, '말')",
            (source_id,),
        )

    def test_a_heard_span_must_have_a_length(self):
        source_id = self.insert_source()
        self.expect_integrity_error(
            "insert into stt_spans (source_id, start_sec, end_sec, model) values (%s, 10, 5, 'faster-whisper:small')",
            (source_id,),
        )

    def test_both_survive_rechunking_and_go_with_the_source(self):
        # 🔴 청크에 매달지 않는다 — 범위를 다시 추출해도 몇십 분 걸린 음성 인식이 남아야 한다.
        source_id, chunk_id, _, _ = self.insert_chain()
        self.conn.execute(
            "insert into transcripts (source_id, origin, start_sec, end_sec, text) values (%s, 'whisper', 0, 1, '말')",
            (source_id,),
        )
        self.conn.execute(
            "insert into stt_spans (source_id, start_sec, end_sec, model) values (%s, 0, 1800, 'faster-whisper:small')",
            (source_id,),
        )
        self.conn.execute("delete from chunks where id = %s", (chunk_id,))
        counts = store.row_counts(self.conn)
        self.assertEqual((counts["transcripts"], counts["stt_spans"]), (1, 1))
        self.conn.execute("delete from sources where id = %s", (source_id,))
        counts = store.row_counts(self.conn)
        self.assertEqual((counts["transcripts"], counts["stt_spans"]), (0, 0))


class QuestionRepliesTest(SchemaTestCase):
    """유튜브 댓글에 단 답글(마이그레이션 016, tease §7-5)."""

    INSERT = """insert into question_replies (question_id, parent_comment_id, video_id, text, status, youtube_comment_id)
                values (%s, %s, 'vid', '답', %s, %s)"""

    def test_one_comment_gets_one_live_reply_but_failures_do_not_count(self):
        # 🔴 같은 댓글에 두 번 달지 않는다. 실패한 것만 다시 달 수 있다.
        question_id = self.insert_question(self.insert_source())
        self.conn.execute(self.INSERT, (question_id, "c1", "FAILED", None))
        self.conn.execute(self.INSERT, (question_id, "c1", "DONE", "c1.r1"))
        self.expect_integrity_error(self.INSERT, (question_id, "c1", "POSTING", None))

    def test_done_needs_the_reply_id(self):
        question_id = self.insert_question(self.insert_source())
        self.expect_integrity_error(self.INSERT, (question_id, "c1", "DONE", None))

    def test_the_record_outlives_the_question(self):
        # 유튜브의 답글은 원본을 지워도 남는다. 어디에 무엇을 달았는지는 남겨 둔다.
        source_id = self.insert_source()
        question_id = self.insert_question(source_id)
        self.conn.execute(self.INSERT, (question_id, "c1", "DONE", "c1.r1"))
        self.conn.execute("delete from sources where id = %s", (source_id,))
        row = self.conn.execute("select question_id, youtube_comment_id from question_replies").fetchone()
        self.assertEqual((row["question_id"], row["youtube_comment_id"]), (None, "c1.r1"))



class ClipLayoutTablesTest(SchemaTestCase):
    """숏폼 편집(019) — 템플릿 · 시리즈. spec 의 모양은 코드(pipeline/templates.py)가 지키고, DB 는 이름 · 계열 · 출처만 본다."""

    def insert_template(self, name: str = "카드", kind: str = "card") -> int:
        return self.conn.execute(
            "insert into templates (name, kind, spec) values (%s, %s, %s) returning id", (name, kind, Jsonb({}))
        ).fetchone()["id"]

    def test_only_the_card_kind_exists_for_now(self):
        self.insert_template()
        self.expect_integrity_error(
            "insert into templates (name, kind, spec) values ('꽉 채움', 'fill', '{}')"
        )

    def test_names_are_unique_and_not_blank(self):
        self.insert_template("잡소리 카드")
        self.expect_integrity_error("insert into templates (name, spec) values ('잡소리 카드', '{}')")
        self.expect_integrity_error("insert into series (name) values ('  ')")

    def test_deleting_a_template_keeps_the_series(self):
        # 시리즈의 배지는 템플릿과 따로 산다 — 템플릿을 지워도 시리즈는 남고 기본 템플릿만 빈다.
        template_id = self.insert_template()
        self.conn.execute("insert into series (name, template_id) values ('잡소리', %s)", (template_id,))
        self.conn.execute("delete from templates where id = %s", (template_id,))
        self.assertIsNone(self.conn.execute("select template_id from series").fetchone()["template_id"])

    def test_deleting_a_series_keeps_the_source(self):
        series_id = self.conn.execute("insert into series (name) values ('잡소리') returning id").fetchone()["id"]
        source_id = self.insert_source()
        self.conn.execute("update sources set series_id = %s where id = %s", (series_id, source_id))
        self.conn.execute("delete from series where id = %s", (series_id,))
        self.assertIsNone(self.conn.execute("select series_id from sources").fetchone()["series_id"])


class AccountTablesTest(SchemaTestCase):
    """계정 쪽(028) — users · memberships · sessions · invites · password_resets.

    🔴 이 테이블들에는 정책이 없다(`store.ACCOUNT_TABLES`). 코드가 실수했을 때 받아 줄 것이 제약뿐이다.
    여기서는 SQL 을 직접 쓴다 — 보려는 것이 제약이기 때문이다. 앱 코드의 SQL 은 `accounts/` 에만 있다(test_boundary).
    """

    def insert_user(self, email: str | None = "kim@example.com", **overrides) -> str:
        values = {"email": email, "name": "김철수", **overrides}
        columns, marks = ", ".join(values), ", ".join("%s" for _ in values)
        row = self.conn.execute(
            f"insert into users ({columns}) values ({marks}) returning id", tuple(values.values())
        ).fetchone()
        # 🔴 바로 굳힌다. 뒤따르는 `expect_integrity_error` 가 rollback 하면 이 계정까지 사라진다(머리 주석).
        self.conn.commit()
        return str(row["id"])

    def workspace(self) -> str:
        return store.current_workspace()

    def test_ids_are_uuid7(self):
        # 시간순으로 늘어나는 uuid — 색인이 한쪽 끝에서만 자란다(결정 11 · 12).
        self.assertEqual(uuid.UUID(self.insert_user()).version, 7)

    def test_emails_are_stored_lowercase_and_unique(self):
        self.insert_user("kim@example.com")
        self.expect_integrity_error("insert into users (email, name) values ('Kim@Example.com', '김')")
        self.expect_integrity_error("insert into users (email, name) values ('kim@example.com', '김')")

    def test_an_account_needs_an_email_unless_it_is_the_guest(self):
        self.expect_integrity_error("insert into users (name) values ('이름만')")
        self.conn.execute("insert into users (name, guest) values ('둘러보기', true)")

    def test_there_is_only_one_guest_and_it_has_no_password(self):
        self.expect_integrity_error(
            "insert into users (name, guest, password_hash) values ('둘러보기', true, 'scrypt$x')"
        )
        self.conn.execute("insert into users (name, guest) values ('둘러보기', true)")
        self.conn.commit()
        self.expect_integrity_error("insert into users (name, guest) values ('둘째', true)")

    def test_names_are_not_blank(self):
        self.expect_integrity_error("insert into users (email, name) values ('a@example.com', '   ')")

    def test_roles_are_the_three_and_one_per_person_per_workspace(self):
        user_id = self.insert_user()
        self.expect_integrity_error(
            "insert into memberships (workspace_id, user_id, role) values (%s, %s, 'admin')", (self.workspace(), user_id)
        )
        self.conn.execute(
            "insert into memberships (workspace_id, user_id, role) values (%s, %s, 'editor')", (self.workspace(), user_id)
        )
        self.conn.commit()
        self.expect_integrity_error(
            "insert into memberships (workspace_id, user_id, role) values (%s, %s, 'owner')", (self.workspace(), user_id)
        )

    def test_an_invite_cannot_carry_the_owner_role_or_be_overused(self):
        for role, used in (("owner", 0), ("editor", 2)):
            with self.subTest(role=role, used=used):
                self.expect_integrity_error(
                    "insert into invites (workspace_id, token_hash, role, expires_at, used_count)"
                    " values (%s, %s, %s, now() + interval '1 day', %s)",
                    (self.workspace(), b"h-" + role.encode(), role, used),
                )

    def test_token_hashes_are_unique(self):
        user_id = self.insert_user()
        self.conn.execute(
            "insert into sessions (user_id, token_hash, expires_at) values (%s, %s, now() + interval '1 hour')",
            (user_id, b"same"),
        )
        self.conn.commit()
        self.expect_integrity_error(
            "insert into sessions (user_id, token_hash, expires_at) values (%s, %s, now() + interval '1 hour')",
            (user_id, b"same"),
        )

    def test_deleting_an_account_takes_its_memberships_sessions_and_links(self):
        user_id = self.insert_user()
        self.conn.execute(
            "insert into memberships (workspace_id, user_id, role) values (%s, %s, 'owner')", (self.workspace(), user_id)
        )
        self.conn.execute(
            "insert into sessions (user_id, token_hash, expires_at) values (%s, %s, now() + interval '1 hour')",
            (user_id, b"s"),
        )
        self.conn.execute(
            "insert into password_resets (user_id, token_hash, expires_at) values (%s, %s, now() + interval '1 hour')",
            (user_id, b"r"),
        )
        self.conn.execute(
            "insert into invites (workspace_id, token_hash, role, created_by, expires_at)"
            " values (%s, %s, 'editor', %s, now() + interval '1 day')", (self.workspace(), b"i", user_id),
        )
        self.conn.execute("delete from users where id = %s", (user_id,))
        for table in ("memberships", "sessions", "password_resets"):
            with self.subTest(table=table):
                self.assertEqual(self.conn.execute(f"select count(*) as n from {table}").fetchone()["n"], 0)
        # 초대는 워크스페이스의 것이다 — 만든 사람이 사라져도 남고, 누가 만들었는지만 빈다.
        self.assertIsNone(self.conn.execute("select created_by from invites").fetchone()["created_by"])

    def test_deleting_a_workspace_takes_its_memberships_and_invites_but_not_the_account(self):
        user_id = self.insert_user()
        self.conn.commit()
        # 워크스페이스를 지우는 것은 운영자의 일이다(범위 밖 — 화면에 없다). 관리 연결로 한다.
        with store.admin(self.url) as admin:
            other = admin.execute("insert into workspaces (name, created_by) values ('지울 곳', %s) returning id",
                                  (user_id,)).fetchone()["id"]
            admin.execute("insert into memberships (workspace_id, user_id, role) values (%s, %s, 'owner')", (other, user_id))
            admin.execute(
                "insert into invites (workspace_id, token_hash, role, expires_at)"
                " values (%s, %s, 'viewer', now() + interval '1 day')", (other, b"i"),
            )
            admin.execute("delete from workspaces where id = %s", (other,))
        for table in ("memberships", "invites"):
            self.assertEqual(self.conn.execute(f"select count(*) as n from {table}").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("select count(*) as n from users").fetchone()["n"], 1)

    def test_a_deleted_creator_leaves_the_workspace_standing(self):
        user_id = self.insert_user()
        self.conn.commit()
        with store.admin(self.url) as admin:
            admin.execute("update workspaces set created_by = %s", (user_id,))
            admin.execute("delete from users where id = %s", (user_id,))
            row = admin.execute("select count(*) as n, count(created_by) as made from workspaces").fetchone()
        self.assertEqual((row["n"], row["made"]), (1, 0))


class WhoDidItTest(SchemaTestCase):
    """누가 했는지는 `stage_calls.user_id` 하나다(028). 워크스페이스와 같은 길로 간다 — 연결에 실린 값을 기본값이 읽는다."""

    def user(self) -> str:
        return str(self.conn.execute(
            "insert into users (email, name) values ('kim@example.com', '김철수') returning id"
        ).fetchone()["id"])

    def test_the_connection_stamps_the_user_on_every_stage_call(self):
        user_id = self.user()
        self.conn.commit()
        store.set_user(user_id)
        self.addCleanup(store.set_user, None)
        with store.connect(self.url) as conn:
            conn.execute("insert into stage_calls (stage) values ('rank')")
            # 긴 잡은 중간에 commit 한다 — 그 뒤에도 남아 있어야 한다(세션 단위 설정).
            conn.commit()
            conn.execute("insert into stage_calls (stage) values ('cut')")
        rows = self.conn.execute("select user_id from stage_calls order by id").fetchall()
        self.assertEqual([str(r["user_id"]) for r in rows], [user_id, user_id])

    def test_without_a_user_it_is_null(self):
        # CLI 와 기동 때의 정리 — 사람이 아니라 운영자의 셸이 한 일이다.
        self.conn.execute("insert into stage_calls (stage) values ('stt')")
        self.assertIsNone(self.conn.execute("select user_id from stage_calls").fetchone()["user_id"])

    def test_a_returned_connection_forgets_its_user(self):
        # 🔴 풀이 연결을 돌려쓴다. 앞 요청의 사람이 남으면 다음 요청의 기록이 그 사람 이름으로 남는다.
        user_id = self.user()
        self.conn.commit()
        store.set_user(user_id)
        with store.connect(self.url) as conn:
            self.assertEqual(conn.execute("select current_setting('app.user_id', true) as u").fetchone()["u"], user_id)
        store.set_user(None)
        for _ in range(store.DEFAULT_POOL_MAX + 2):
            with store.connect(self.url) as conn:
                self.assertIn(conn.execute("select current_setting('app.user_id', true) as u").fetchone()["u"], ("", None))

    def test_deleting_the_account_keeps_the_record(self):
        user_id = self.user()
        self.conn.execute("insert into stage_calls (stage, user_id) values ('rank', %s)", (user_id,))
        self.conn.execute("delete from users where id = %s", (user_id,))
        row = self.conn.execute("select user_id, workspace_id from stage_calls").fetchone()
        self.assertIsNone(row["user_id"])
        self.assertEqual(str(row["workspace_id"]), store.current_workspace())


if __name__ == "__main__":
    unittest.main()
