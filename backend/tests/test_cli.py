"""CLI 가 파이프라인 함수를 **맞는 인자로** 부르는가.

v8 에서 `requested_by_admin_id` 를 지울 때 API·pipeline 은 고쳤는데 CLI 만 옛 인자를 넘기고
있었고, CLI 를 도는 테스트가 없어 한 달 가까이 `sm rank run` 이 TypeError 로 죽었다.
`autospec=True` 가 시그니처를 강제하므로, 다음에 인자를 바꾸면 여기서 먼저 걸린다.

DB 는 비운 테스트 Postgres(tests/support.reset_db). CLI 가 `config.load()` 로 받는 cfg 의
database_url 이 그 DB 를 가리키므로 여기서 심은 행을 CLI 가 실제로 읽는다.
"""

import dataclasses
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from psycopg.types.json import Jsonb

import importlib

from shorts_maker import accounts, cli, config
from shorts_maker.accounts import resets, sessions, users, workspaces
from shorts_maker.answers import clusters

main_module = importlib.import_module("shorts_maker.cli.main")
from shorts_maker.pipeline import concepts, ingest, ranking, segmentation, stt
from shorts_maker.db import store

from .support import join, make_config, make_user, other_workspace, reset_db


class RankRunTest(unittest.TestCase):
    def setUp(self):
        reset_db()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))
        with store.connect(self.cfg.database_url) as conn:
            conn.execute(
                "insert into sources (title, content_type, path, fingerprint)"
                " values ('t', 'LECTURE', 'a.mp4', 'sha256:a')"
            )
            # ranked 는 jsonb — 문자열이 아니라 Jsonb 로 감싼 dict 를 넣는다.
            conn.execute(
                "insert into runs (source_id, status, ranked) values (1, 'DONE', %s)",
                (Jsonb({"ranked": [{"idx": 0, "score": 90, "reason": "r"}], "excluded": []}),),
            )
            conn.commit()

    def test_calls_run_for_source_with_its_real_signature(self):
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(ranking, "run_for_source", autospec=True, return_value=1) as run,
            redirect_stdout(io.StringIO()),
        ):
            code = cli.main(["rank", "run", "1", "--criteria", "핵심 논지"])
        self.assertEqual(code, 0)
        run.assert_called_once()
        # 셋째 자리는 컨셉(ee116a0). 플래그가 없으면 None — 컨셉 없는 run 이다.
        self.assertEqual(run.call_args.args[2:], (1, "핵심 논지", None))

    def test_passes_the_concept_flag_through(self):
        concept = concepts.KEYS[0]
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(ranking, "run_for_source", autospec=True, return_value=1) as run,
            redirect_stdout(io.StringIO()),
        ):
            code = cli.main(["rank", "run", "1", "--concept", concept])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[2:], (1, None, concept))


class ChunkAddTest(unittest.TestCase):
    def setUp(self):
        reset_db()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))
        with store.connect(self.cfg.database_url) as conn:
            conn.execute(
                "insert into sources (title, content_type, path, fingerprint)"
                " values ('t', 'LECTURE', 'a.mp4', 'sha256:a')"
            )
            conn.execute(
                "insert into chunks (source_id, idx, start_sec, end_sec, path) values (1, 0, 0, 60, 'c.wav')"
            )
            conn.execute("insert into stage_calls (source_id, stage, latency_ms) values (1, 'chunk', 1)")
            conn.commit()

    def test_replace_flag_reaches_add_chunks(self):
        # 🔴 구간은 사용자가 고르지 않는다 — 길이를 보고 코드가 나눈다. CLI 도 --start/--end 를 받지 않는다.
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(ingest, "add_chunks", autospec=True, return_value=[1, 2]) as add,
            redirect_stdout(io.StringIO()) as out,
        ):
            code = cli.main(["chunk", "add", "1", "--replace"])
        self.assertEqual(code, 0)
        self.assertEqual(add.call_args.args[2], 1)
        self.assertEqual(add.call_args.kwargs, {"replace": True})
        self.assertIn("조각 2개", out.getvalue())

    def test_stt_and_segment_take_a_source_id(self):
        # 청크 id 를 요구하면 사용자가 내부 구조를 알아야 한다.
        for argv, module, name in (
            (["stt", "run", "1"], stt, "run_for_source"),
            (["segment", "run", "1"], segmentation, "run_for_source"),
        ):
            with self.subTest(argv=argv):
                with (
                    mock.patch.object(config, "load", return_value=self.cfg),
                    mock.patch.object(module, name, autospec=True, return_value=[]),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(cli.main(argv), 0)


class AnswersCommandTest(unittest.TestCase):
    """`sm answers ...` 가 실제로 도는가.

    🔴 CLI 는 테스트가 없으면 조용히 썩는다 — v8 에서 `sm rank run` 이 한 달간 죽어 있었고,
    이번에도 `sm answers eval-cluster` 가 import 누락으로 죽은 채 스위트는 전부 통과했다.
    Gemini 는 부르지 않는다(대역). 여기서 보는 건 배선이지 묶기 품질이 아니다.
    """

    def setUp(self):
        self.url = reset_db()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))
        with store.connect(self.cfg.database_url) as conn:
            conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:a', 'DONE')"
            )
            conn.commit()

    def run_cli(self, argv, aggregate_result=None):
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(
                clusters, "aggregate", autospec=True,
                return_value=aggregate_result or {"newClusters": 0, "assigned": 0, "pending": 0, "theta": 0.85},
            ) as aggregate,
            redirect_stdout(io.StringIO()) as out,
        ):
            code = cli.main(argv)
        return code, out.getvalue(), aggregate

    def test_aggregate_calls_the_real_function_with_the_source_id(self):
        code, _, aggregate = self.run_cli(["answers", "aggregate", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(aggregate.call_args.args[2], 1)

    def test_list_reports_when_there_are_no_questions(self):
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            redirect_stdout(io.StringIO()) as out,
        ):
            code = cli.main(["answers", "list", "1"])
        self.assertEqual(code, 1)
        self.assertIn("질문이 없다", out.getvalue())

    def test_eval_inserts_the_whole_set_then_cleans_up(self):
        # 🔴 평가용 질문이 진짜 시청자 질문과 섞이면 수요 순위가 거짓이 된다. 기본은 지우는 것이다.
        seen = {}

        def fake_aggregate(conn, cfg, source_id):
            seen["theta"] = cfg.cluster_theta
            seen["inserted"] = conn.execute(
                "select count(*) as n from questions where source_id = %s", (source_id,)
            ).fetchone()["n"]
            return {"newClusters": 0, "assigned": 0, "pending": seen["inserted"], "theta": cfg.cluster_theta}

        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(clusters, "aggregate", side_effect=fake_aggregate),
            redirect_stdout(io.StringIO()) as out,
        ):
            code = cli.main(["answers", "eval-cluster", "1", "--theta", "0.77"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["theta"], 0.77)
        self.assertGreater(seen["inserted"], 10)
        self.assertIn("쪼개진 그룹", out.getvalue())
        with store.connect(self.cfg.database_url) as conn:
            left = conn.execute("select count(*) as n from questions").fetchone()["n"]
        self.assertEqual(left, 0)

    def test_eval_keeps_the_questions_when_asked(self):
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(clusters, "aggregate", autospec=True,
                              return_value={"newClusters": 0, "assigned": 0, "pending": 0, "theta": 0.85}),
            redirect_stdout(io.StringIO()),
        ):
            cli.main(["answers", "eval-cluster", "1", "--keep"])
        with store.connect(self.cfg.database_url) as conn:
            left = conn.execute("select count(*) as n from questions").fetchone()["n"]
        self.assertGreater(left, 10)

    def test_the_eval_set_parses_and_has_groups_worth_separating(self):
        payload = json.loads(main_module.EVAL_PATH.read_text(encoding="utf-8"))
        groups = {q["group"] for q in payload["questions"]}
        self.assertGreaterEqual(len(groups), 5)
        # 붙으면 안 되는 쌍이 실제로 들어 있어야 θ 의 상한을 잴 수 있다.
        self.assertIn("salary", groups)
        self.assertIn("overtime", groups)

    def test_eval_restores_real_questions_and_removes_its_clusters(self):
        """🔴 평가가 실제 데이터를 건드리면 안 된다.

        실제로 겪었다(2026-09-06): 사용자가 시청자 화면에 남긴 진짜 질문 하나가 평가 실행의
        집계에 함께 묶여, 평가용 문장에 맞춰 지어진 클러스터에 남았다.
        """
        with store.connect(self.cfg.database_url) as conn:
            real_cluster = conn.execute(
                "insert into question_clusters (source_id, canonical_text) values (1, '원래 있던 그룹?') returning id"
            ).fetchone()["id"]
            real_question = conn.execute(
                "insert into questions (source_id, text, viewer_id, cluster_id)"
                " values (1, '진짜 시청자 질문', 'v1', %s) returning id",
                (real_cluster,),
            ).fetchone()["id"]
            conn.commit()

        def fake_aggregate(conn, cfg, source_id):
            # 집계는 실제로 미분류 질문을 묶는다 — 평가용 질문에 진짜 질문이 딸려 들어가는 상황을 흉내낸다.
            made = conn.execute(
                "insert into question_clusters (source_id, canonical_text) values (%s, '평가가 지은 문장?') returning id",
                (source_id,),
            ).fetchone()["id"]
            conn.execute("update questions set cluster_id = %s where source_id = %s", (made, source_id))
            conn.commit()
            return {"newClusters": 1, "assigned": 1, "pending": 1, "theta": cfg.cluster_theta}

        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            mock.patch.object(clusters, "aggregate", side_effect=fake_aggregate),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(cli.main(["answers", "eval-cluster", "1"]), 0)

        self.assertIn("실제 질문 1개", out.getvalue())
        with store.connect(self.cfg.database_url) as conn:
            row = conn.execute(
                "select text, cluster_id from questions where id = %s", (real_question,)
            ).fetchone()
            names = [r["canonical_text"] for r in conn.execute("select canonical_text from question_clusters")]
        # 진짜 질문은 남고, 원래 소속으로 돌아왔고, 평가가 지은 클러스터는 사라졌다.
        self.assertEqual(row["text"], "진짜 시청자 질문")
        self.assertEqual(row["cluster_id"], real_cluster)
        self.assertEqual(names, ["원래 있던 그룹?"])


class TeaseCliTest(unittest.TestCase):
    """`sm tease` — 데모 리허설 도구의 배선.

    🔴 CLI 는 런타임에만 깨진다. 인자 하나가 어긋나도 테스트가 없으면 **무대에서 처음 만난다** —
    그건 이 명령군을 만든 이유와 정면으로 어긋난다.
    """

    def setUp(self):
        self.url = reset_db()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))
        with store.connect(self.url) as conn:
            self.source_id = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('설명회', 'LECTURE', 'a.mp4', 'sha256:a', 'DONE') returning id"
            ).fetchone()["id"]
            conn.commit()

    def run_cli(self, argv: list[str]) -> tuple[int, str]:
        # stderr 도 삼킨다 — 안 그러면 "없음" 같은 오류 문구가 테스트 출력에 섞여 흐른다.
        with (
            mock.patch.object(config, "load", return_value=self.cfg),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.main(argv)
        return code, out.getvalue() + err.getvalue()

    def rows(self, sql: str) -> int:
        with store.connect(self.url) as conn:
            return conn.execute(sql).fetchone()["n"]

    def write_questions(self, payload) -> Path:
        path = Path(self._dir.name) / "q.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def test_check_prints_all_five_steps(self):
        # 8단계에서 시청자 화면에 기대던 셋이 빠졌다(2026-11-30, update_plan D17).
        code, output = self.run_cli(["tease", "check", str(self.source_id)])
        self.assertEqual(code, 0)
        for step in range(1, 6):
            self.assertIn(f"] {step}. ", output)
        self.assertNotIn("] 6. ", output)

    def test_seed_no_longer_takes_likes(self):
        # 좋아요를 걷어내며 `--likes` 도 없앴다. 옛 리허설 스크립트가 그대로 돌면 argparse 가 2 로 끊는다 —
        # 조용히 무시하면 "좋아요가 붙은 줄 알았는데 안 붙은" 채로 무대에 선다.
        with self.assertRaises(SystemExit) as stopped:
            self.run_cli(["tease", "seed", str(self.source_id), "--likes", "3"])
        self.assertEqual(stopped.exception.code, 2)

    def test_check_succeeds_even_when_steps_are_blocked(self):
        # 🔴 점검 도구가 실패한 게 아니라 결과를 보고한 것이다. 0 이 아니면 스크립트가 멈춘다.
        code, output = self.run_cli(["tease", "check", str(self.source_id)])
        self.assertEqual(code, 0)
        self.assertIn("막힘", output)

    def test_check_on_a_missing_source_does_not_crash(self):
        code, output = self.run_cli(["tease", "check", "999999"])
        self.assertEqual(code, 0)
        self.assertIn("없음", output)

    def test_seed_puts_questions_in_and_says_it_did_not_aggregate(self):
        path = self.write_questions(
            {"questions": [{"group": "a", "text": "연봉은?"}, {"group": "a", "text": "초봉은?"}]}
        )
        code, output = self.run_cli(["tease", "seed", str(self.source_id), "--file", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(self.rows("select count(*) as n from questions"), 2)
        self.assertEqual(self.rows("select count(*) as n from question_clusters"), 0)
        self.assertIn("집계", output)

    def test_seed_respects_the_limit(self):
        path = self.write_questions([{"group": "a", "text": f"질문 {n}"} for n in range(5)])
        self.run_cli(["tease", "seed", str(self.source_id), "--file", str(path), "--limit", "2"])
        self.assertEqual(self.rows("select count(*) as n from questions"), 2)

    def test_seed_on_a_missing_source_stops_before_writing(self):
        code, _ = self.run_cli(["tease", "seed", "999999"])
        self.assertEqual(code, 2)
        self.assertEqual(self.rows("select count(*) as n from questions"), 0)

    def test_reset_refuses_without_yes(self):
        """🔴 되돌릴 수 없는 일이다. 실수로 준비 자산을 날리지 않게 한 번 막는다."""
        with store.connect(self.url) as conn:
            conn.execute(
                "insert into questions (source_id, text, viewer_id) values (%s, 'q', 'v1')",
                (self.source_id,),
            )
            conn.commit()
        code, output = self.run_cli(["tease", "reset", str(self.source_id)])
        self.assertEqual(code, 1)
        self.assertIn("--yes", output)
        self.assertEqual(self.rows("select count(*) as n from questions"), 1)

    def test_reset_with_yes_clears_the_questions(self):
        with store.connect(self.url) as conn:
            conn.execute(
                "insert into questions (source_id, text, viewer_id) values (%s, 'q', 'v1')",
                (self.source_id,),
            )
            conn.commit()
        code, output = self.run_cli(["tease", "reset", str(self.source_id), "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(self.rows("select count(*) as n from questions"), 0)
        self.assertIn("준비물", output)


EMAIL, PASSWORD = "kim@example.com", "correct-horse-battery"


class AccountCliTest(unittest.TestCase):
    """`sm user` · `sm workspace` · `sm member` — 운영자의 손(2026-11-30, update_plan D19).

    화면에 없는 일이 여기 있다: 첫 계정 · 재설정 링크 · 정지 · 둘러보기 계정. 🔴 이 명령들이 깨지면 **아무도 못 들어오는
    서버**가 된다 — 가입 문은 기본이 닫혀 있고(invite) 첫 owner 는 이 명령으로만 선다.
    """

    def setUp(self):
        self.url = reset_db()
        self.workspace_id = store.current_workspace()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))

    def run_cli(self, argv: list[str], passwords: tuple = (PASSWORD, PASSWORD), cfg=None) -> tuple[int, str]:
        with (
            mock.patch.object(config, "load", return_value=cfg or self.cfg),
            # 🔴 비밀번호는 인자가 아니라 물어서 받는다. 테스트는 그 물음에 답한다.
            mock.patch.object(main_module.getpass, "getpass", side_effect=list(passwords)),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.main(argv)
        return code, out.getvalue() + err.getvalue()

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with store.connect(self.url) as conn:
            return conn.execute(sql, params).fetchall()

    # ---- sm user

    def test_user_create_asks_for_the_password_and_makes_no_workspace(self):
        code, output = self.run_cli(["user", "create", EMAIL, "--name", "김철수"])
        self.assertEqual(code, 0, output)
        self.assertNotIn(PASSWORD, output)
        with store.connect(self.url) as conn:
            user = users.authenticate(conn, EMAIL, PASSWORD)
            self.assertEqual(user["name"], "김철수")
            # 가입과 다르다 — 운영자는 이미 있는 워크스페이스에 owner 를 세우려고 이 명령을 쓴다.
            self.assertEqual(workspaces.of_user(conn, user["id"]), [])
        self.assertIn("sm member add", output)

    def test_user_create_falls_back_to_the_local_part_for_the_name(self):
        self.assertEqual(self.run_cli(["user", "create", EMAIL])[0], 0)
        self.assertEqual(self.query("select name from users")[0]["name"], "kim")

    def test_user_create_refuses_mismatched_or_weak_passwords(self):
        for passwords in ((PASSWORD, PASSWORD + "x"), ("short", "short")):
            with self.subTest(passwords=len(passwords[0])):
                code, output = self.run_cli(["user", "create", EMAIL], passwords=passwords)
                self.assertEqual(code, 1)
                self.assertIn("오류", output)
        self.assertEqual(self.query("select count(*) as n from users")[0]["n"], 0)

    def test_user_create_refuses_a_taken_email(self):
        make_user(self.url, email=EMAIL)
        self.assertEqual(self.run_cli(["user", "create", EMAIL])[0], 1)

    def test_the_guest_account_is_made_without_a_password_and_only_once(self):
        code, output = self.run_cli(["user", "create", "--guest"], passwords=())
        self.assertEqual(code, 0, output)
        row = self.query("select guest, email, password_hash from users")[0]
        self.assertEqual((row["guest"], row["email"], row["password_hash"]), (True, None, None))
        self.assertEqual(self.run_cli(["user", "create", "--guest"], passwords=())[0], 1)

    def test_user_list_shows_where_each_account_belongs(self):
        code, output = self.run_cli(["user", "list"])
        self.assertEqual(code, 0)
        self.assertIn("sm user create", output)  # 비어 있으면 할 일을 알려 준다
        join(self.url, self.workspace_id, make_user(self.url, email=EMAIL), "owner")
        make_user(self.url, email="lee@example.com")
        output = self.run_cli(["user", "list"])[1]
        self.assertIn(EMAIL, output)
        self.assertIn("테스트 워크스페이스(owner)", output)
        self.assertIn("소속 없음", output)
        self.assertNotIn("scrypt", output)

    def test_reset_link_carries_a_token_that_sets_a_new_password(self):
        user_id = make_user(self.url, email=EMAIL)
        code, output = self.run_cli(["user", "reset-link", EMAIL])
        self.assertEqual(code, 0, output)
        # 🔴 토큰은 `#` 뒤에 있다 — 서버로 가지 않는 자리다.
        found = re.search(r"/studio/reset#([A-Za-z0-9_-]{20,})", output)
        self.assertIsNotNone(found, output)
        with store.connect(self.url) as conn:
            self.assertEqual(resets.redeem(conn, found.group(1), "a-brand-new-password"), user_id)
            self.assertEqual(users.authenticate(conn, EMAIL, "a-brand-new-password")["id"], user_id)
        # DB 에는 토큰이 아니라 그 해시만 있다.
        stored = bytes(self.query("select token_hash from password_resets")[0]["token_hash"])
        self.assertNotIn(found.group(1).encode(), stored)

    def test_reset_link_for_an_unknown_account_fails(self):
        code, output = self.run_cli(["user", "reset-link", "nobody@example.com"])
        self.assertEqual(code, 1)
        self.assertIn("그런 계정이 없다", output)

    def test_disable_ends_the_sessions_and_enable_does_not_bring_them_back(self):
        user_id = make_user(self.url, email=EMAIL)
        with store.connect(self.url) as conn:
            token = sessions.create(conn, user_id, 12)
        self.assertEqual(self.run_cli(["user", "disable", EMAIL])[0], 0)
        with store.connect(self.url) as conn:
            self.assertIsNone(sessions.find(conn, token, None, 12))
        self.assertEqual(self.run_cli(["user", "enable", EMAIL])[0], 0)
        with store.connect(self.url) as conn:
            self.assertIsNone(sessions.find(conn, token, None, 12))
            self.assertIsNone(users.get(conn, user_id)["disabled_at"])

    # ---- sm workspace

    def test_workspace_list_flags_the_ones_without_an_owner(self):
        # 027 이 만든 "기본 워크스페이스" 가 이 상태로 시작한다 — 누구에게도 보이지 않는다.
        code, output = self.run_cli(["workspace", "list"])
        self.assertEqual(code, 0)
        self.assertIn(self.workspace_id, output)
        self.assertIn("owner 없음", output)
        join(self.url, self.workspace_id, make_user(self.url, email=EMAIL), "owner")
        self.assertNotIn("owner 없음", self.run_cli(["workspace", "list"])[1])

    def test_workspace_create_makes_the_owner_and_ignores_the_per_person_cap(self):
        make_user(self.url, email=EMAIL)
        for n in range(workspaces.MAX_CREATED + 1):
            code, output = self.run_cli(["workspace", "create", f"팀 {n}", "--owner", EMAIL])
            self.assertEqual(code, 0, output)
        owned = self.query("select count(*) as n from memberships where role = 'owner'")[0]["n"]
        self.assertEqual(owned, workspaces.MAX_CREATED + 1)
        self.assertEqual(self.run_cli(["workspace", "create", "팀", "--owner", "nobody@example.com"])[0], 1)

    # ---- sm member

    def test_member_add_list_remove(self):
        make_user(self.url, email=EMAIL)
        make_user(self.url, email="lee@example.com")
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, EMAIL, "owner"])[0], 0)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, "lee@example.com", "editor"])[0], 0)
        output = self.run_cli(["member", "list", self.workspace_id])[1]
        self.assertIn("멤버 2", output)
        self.assertRegex(output, r"owner\s+kim@example\.com")
        self.assertRegex(output, r"editor\s+lee@example\.com")
        self.assertEqual(self.run_cli(["member", "remove", self.workspace_id, "lee@example.com"])[0], 0)
        self.assertIn("멤버 1", self.run_cli(["member", "list", self.workspace_id])[1])

    def test_member_add_needs_a_role_and_refuses_a_second_add(self):
        make_user(self.url, email=EMAIL)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, EMAIL])[0], 1)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, EMAIL, "editor"])[0], 0)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, EMAIL, "owner"])[0], 1)

    def test_the_guest_joins_as_a_viewer_and_nothing_else(self):
        make_user(self.url, guest=True)
        # 🔴 argparse 는 `editor` 를 이메일 칸에 넣는다. 그 값을 버리면 적은 역할이 말없이 viewer 가 된다.
        for role in ("editor", "owner"):
            with self.subTest(role=role):
                code, output = self.run_cli(["member", "add", self.workspace_id, "--guest", role])
                self.assertEqual(code, 1, output)
                self.assertIn("viewer", output)
        self.assertEqual(self.query("select count(*) as n from memberships")[0]["n"], 0)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, "--guest"])[0], 0)
        self.assertEqual([r["role"] for r in self.query("select role from memberships")], ["viewer"])
        self.assertIn("(둘러보기)", self.run_cli(["member", "list", self.workspace_id])[1])

    def test_the_guest_can_be_added_with_the_viewer_role_spelled_out(self):
        make_user(self.url, guest=True)
        self.assertEqual(self.run_cli(["member", "add", self.workspace_id, "--guest", "viewer"])[0], 0)
        self.assertEqual([r["role"] for r in self.query("select role from memberships")], ["viewer"])

    def test_guest_and_an_email_together_are_refused(self):
        # 둘 중 하나를 버리면 운영자가 가리킨 계정이 아닌 쪽에 일이 일어난다.
        make_user(self.url, guest=True)
        user_id = make_user(self.url, email=EMAIL)
        for argv in (
            ["user", "disable", EMAIL, "--guest"],
            ["member", "add", self.workspace_id, EMAIL, "viewer", "--guest"],
            ["member", "remove", self.workspace_id, EMAIL, "--guest"],
        ):
            with self.subTest(argv=argv[:2]):
                code, output = self.run_cli(argv)
                self.assertEqual(code, 1, output)
                self.assertIn("--guest", output)
        rows = self.query("select count(*) filter (where disabled_at is not null) as off from users")
        self.assertEqual(rows[0]["off"], 0)
        self.assertEqual(self.query("select count(*) as n from memberships")[0]["n"], 0)
        self.assertIsNotNone(user_id)

    def test_the_last_owner_cannot_be_removed(self):
        join(self.url, self.workspace_id, make_user(self.url, email=EMAIL), "owner")
        code, output = self.run_cli(["member", "remove", self.workspace_id, EMAIL])
        self.assertEqual(code, 1)
        self.assertIn("마지막 owner", output)

    def test_a_bad_workspace_id_says_where_to_look(self):
        for bad in ("not-a-uuid", "00000000-0000-7000-8000-000000000000"):
            with self.subTest(bad=bad):
                code, output = self.run_cli(["member", "list", bad])
                self.assertEqual(code, 1)
                self.assertIn("sm workspace list", output)


class WorkspaceFlagTest(unittest.TestCase):
    """영상을 만지는 명령은 워크스페이스를 받아야 돈다 — `--workspace` 가 먼저, 없으면 `SHORTS_WORKSPACE`."""

    def setUp(self):
        self.url = reset_db()
        self.mine = store.current_workspace()
        self.theirs = other_workspace(self.url)
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.cfg = make_config(Path(self._dir.name))
        for workspace, title in ((self.mine, "우리 강연"), (self.theirs, "남의 강연")):
            with store.use_workspace(workspace), store.connect(self.url) as conn:
                conn.execute(
                    "insert into sources (title, content_type, path, fingerprint, status)"
                    " values (%s, 'LECTURE', 'a.mp4', 'sha256:a', 'DONE')", (title,),
                )
        # CLI 는 한 프로세스가 한 명령이라 워크스페이스를 넣고 되돌리지 않는다. 테스트는 한 프로세스에서 여럿이 돈다.
        self.addCleanup(store.set_workspace, None)

    def run_cli(self, argv: list[str], workspace: str = "") -> tuple[int, str]:
        store.set_workspace(None)
        cfg = dataclasses.replace(self.cfg, workspace=workspace)
        with (
            mock.patch.object(config, "load", return_value=cfg),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.main(argv)
        return code, out.getvalue() + err.getvalue()

    def test_without_a_workspace_the_command_is_refused(self):
        # 🔴 거절하지 않으면 워크스페이스 없는 연결이 0행을 보고 "등록된 원본 없음" 이라는 **거짓 답**을 낸다.
        code, output = self.run_cli(["source", "list"])
        self.assertEqual(code, 1)
        self.assertIn("--workspace", output)
        self.assertNotIn("등록된 원본 없음", output)

    def test_the_flag_picks_the_workspace(self):
        code, output = self.run_cli(["--workspace", self.theirs, "source", "list"])
        self.assertEqual(code, 0, output)
        self.assertIn("남의 강연", output)
        self.assertNotIn("우리 강연", output)

    def test_the_env_setting_is_the_fallback_and_the_flag_wins(self):
        self.assertIn("우리 강연", self.run_cli(["source", "list"], workspace=self.mine)[1])
        output = self.run_cli(["--workspace", self.theirs, "source", "list"], workspace=self.mine)[1]
        self.assertIn("남의 강연", output)
        self.assertNotIn("우리 강연", output)

    def test_an_unknown_workspace_is_refused_before_any_work(self):
        for bad in ("not-a-uuid", "00000000-0000-7000-8000-000000000000"):
            with self.subTest(bad=bad):
                code, output = self.run_cli(["--workspace", bad, "source", "list"])
                self.assertEqual(code, 1)
                self.assertIn("sm workspace list", output)

    def test_account_commands_need_no_workspace(self):
        self.assertEqual(self.run_cli(["workspace", "list"])[0], 0)
        self.assertEqual(self.run_cli(["user", "list"])[0], 0)

    def test_the_error_type_is_the_one_main_catches(self):
        # `_enter_workspace` 의 거절이 main 의 except 목록에 없으면 트레이스백으로 죽는다.
        with self.assertRaises(accounts.AccountError):
            main_module._enter_workspace(dataclasses.replace(self.cfg, workspace=""), None)


if __name__ == "__main__":
    unittest.main()
