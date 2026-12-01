"""파일과 잡은 행 수준 보안이 닿지 않는다 — 워크스페이스로 갈리는지를 여기서 지킨다(5단계, update_plan D21).

파일: 원본은 `<뿌리>/w/<워크스페이스>/`, 산출물도 같다. `/api/media` 의 나열 · 등록 · 삭제 · 용량이 그 폴더 안으로 닫힌다.
잡: 워커는 서버에 하나라 다른 팀의 잡이 도는 동안 내 실행도 거절되지만, **무엇이** 도는지는 그 팀의 것이다.
"""

import tempfile
import threading
import unittest
from pathlib import Path

from shorts_maker import jobs
from shorts_maker.db import store
from shorts_maker.http import deps, server
from shorts_maker.pipeline import media

from ..support import api_client, make_config, other_workspace, reset_db

SECRET_NAME = "theirs-Zx9Qk2.mp4"


class ResourceTestCase(unittest.TestCase):
    def setUp(self):
        self.url = reset_db()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        saved_cfg, saved_queue = deps.cfg, deps.queue
        self.addCleanup(lambda: setattr(deps, "cfg", saved_cfg))
        self.addCleanup(lambda: setattr(deps, "queue", saved_queue))
        deps.cfg = make_config(self.root, web_dir=self.root / "none")
        deps.queue = jobs.JobQueue()
        self.mine = api_client(server.app, role="editor")
        self.their_workspace = other_workspace(self.url)
        self.theirs = api_client(server.app, role="editor", workspace_id=self.their_workspace)


class MediaFolderTest(ResourceTestCase):
    def setUp(self):
        super().setUp()
        with store.use_workspace(self.their_workspace):
            deps.cfg.source_dir.mkdir(parents=True)
            (deps.cfg.source_dir / SECRET_NAME).write_bytes(b"\0" * 4096)
            deps.cfg.work_dir.mkdir(parents=True)
            (deps.cfg.work_dir / "source1_chunk0.wav").write_bytes(b"\0" * 8192)
            self.their_file = deps.cfg.source_dir / SECRET_NAME

    def test_the_two_folders_are_different(self):
        mine = deps.cfg.source_dir
        with store.use_workspace(self.their_workspace):
            self.assertNotEqual(mine, deps.cfg.source_dir)
            self.assertEqual(mine.parent, deps.cfg.source_dir.parent)

    def test_the_listing_shows_only_my_folder(self):
        listing = self.mine.get("/api/media")
        self.assertEqual(200, listing.status_code, listing.text)
        self.assertEqual([], listing.json()["items"])
        self.assertNotIn(SECRET_NAME, listing.text)
        # 주인에게는 보인다 — 가린 것이 아니라 가른 것이다.
        self.assertEqual([SECRET_NAME], [i["name"] for i in self.theirs.get("/api/media").json()["items"]])

    def test_usage_counts_only_my_folder(self):
        disk = self.mine.get("/api/media").json()["disk"]
        self.assertEqual((0, 0), (disk["sourcesBytes"], disk["workBytes"]))
        theirs = self.theirs.get("/api/media").json()["disk"]
        self.assertEqual((4096, 8192), (theirs["sourcesBytes"], theirs["workBytes"]))
        # 🔴 디스크 전체의 크기와 쓴 양은 싣지 않는다 — 전체에서 내 것을 빼면 다른 팀의 양이 나온다. 남은 자리만 준다.
        self.assertEqual({"freeBytes", "sourcesBytes", "workBytes"}, set(disk))

    def test_the_same_video_in_both_survives_a_delete_in_one(self):
        """5단계의 완료 조건(설계 12절): 두 워크스페이스가 같은 유튜브 영상을 각자 등록하고 한쪽을 지워도 다른 쪽이 남는다.

        같은 영상은 파일 이름(`<유튜브 id>.mp4`)도 지문도 같다. 폴더가 하나였다면 한쪽의 삭제가 다른 쪽의 원본을 지운다.
        """
        name, ids = "abcDEF12345.mp4", {}
        for workspace_id in (self.mine.workspace_id, self.their_workspace):
            with store.use_workspace(workspace_id), store.connect(self.url) as conn:
                deps.cfg.source_dir.mkdir(parents=True, exist_ok=True)
                deps.cfg.work_dir.mkdir(parents=True, exist_ok=True)
                (deps.cfg.source_dir / name).write_bytes(b"\0" * 1024)
                (deps.cfg.work_dir / "same_chunk0.wav").write_bytes(b"\0" * 512)
                source_id = conn.execute(
                    "insert into sources (title, content_type, path, fingerprint, status, youtube_id)"
                    " values ('같은 강연', 'LECTURE', %s, 'sha256:same', 'DONE', 'abcDEF12345') returning id", (name,),
                ).fetchone()["id"]
                conn.execute(
                    "insert into chunks (source_id, idx, start_sec, end_sec, path) values (%s, 0, 0, 60, 'same_chunk0.wav')",
                    (source_id,),
                )
                ids[workspace_id] = source_id

        removed = self.mine.delete(f"/api/media/{name}")
        self.assertEqual(200, removed.status_code, removed.text)
        self.assertEqual(ids[self.mine.workspace_id], removed.json()["sourceId"])
        self.assertEqual(2, len(removed.json()["removed"]))

        self.assertEqual(404, self.mine.get(f"/api/sources/{ids[self.mine.workspace_id]}").status_code)
        self.assertEqual(200, self.theirs.get(f"/api/sources/{ids[self.their_workspace]}").status_code)
        with store.use_workspace(self.their_workspace):
            self.assertTrue((deps.cfg.source_dir / name).is_file(), "다른 워크스페이스의 원본이 함께 지워졌다")
            self.assertTrue((deps.cfg.work_dir / "same_chunk0.wav").is_file(), "다른 워크스페이스의 청크가 함께 지워졌다")
        with store.use_workspace(self.mine.workspace_id):
            self.assertFalse((deps.cfg.source_dir / name).exists())
            self.assertFalse((deps.cfg.work_dir / "same_chunk0.wav").exists())

    def test_i_cannot_delete_their_file(self):
        response = self.mine.delete(f"/api/media/{SECRET_NAME}")
        self.assertTrue(self.their_file.exists(), "남의 워크스페이스의 원본이 지워졌다")
        # 내 폴더에 없는 이름을 지울 때와 같은 응답이다 — 있다는 것을 알리지 않는다.
        self.assertEqual(
            (response.status_code, response.json()),
            (lambda r: (r.status_code, r.json()))(self.mine.delete("/api/media/no-such-file.mp4")),
        )

    def test_i_cannot_register_their_file(self):
        body = {"title": "남의 영상", "contentType": "LECTURE"}
        response = self.mine.post(f"/api/media/{SECRET_NAME}/register", json=body)
        missing = self.mine.post("/api/media/no-such-file.mp4/register", json=body)
        self.assertEqual((missing.status_code, missing.text.replace("no-such-file.mp4", SECRET_NAME)),
                         (response.status_code, response.text))
        self.assertGreaterEqual(response.status_code, 400)
        with store.connect(self.url) as conn:
            self.assertEqual(0, conn.execute("select count(*) as n from sources").fetchone()["n"])

    def test_a_path_cannot_climb_into_their_folder(self):
        # 이름에 구분자가 있으면 거절한다 — `../<남의 id>/파일` 로 옆 폴더를 가리킬 수 없다.
        with self.assertRaises(media.MediaError):
            media.resolve(deps.cfg, f"../{self.their_workspace}/{SECRET_NAME}")

    def test_no_folder_without_a_workspace(self):
        # 🔴 워크스페이스 없이 뿌리를 돌려주면 그 코드는 모든 워크스페이스의 파일을 본다.
        with store.use_workspace(None):
            with self.assertRaises(RuntimeError):
                deps.cfg.source_dir
            with self.assertRaises(RuntimeError):
                deps.cfg.work_dir


class OtherTeamsJobTest(ResourceTestCase):
    """다른 팀의 잡이 도는 동안 — 거절은 되지만 무엇인지는 안 보인다."""

    def setUp(self):
        super().setUp()
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.job = deps.queue.submit(
            "stt", f"source 41 · {SECRET_NAME}", lambda: self.release.wait(5), workspace_id=self.their_workspace,
        )

    def test_status_says_something_is_running_but_not_what(self):
        active = self.mine.get("/api/status").json()["activeJob"]
        self.assertTrue(active["otherWorkspace"])
        self.assertEqual(jobs.OTHER_WORKSPACE, active["kind"])
        self.assertEqual(self.job.created_at, active["createdAt"])   # "언제부터" 는 준다 — 배너의 경과 시간
        for leaked in (SECRET_NAME, "source 41", "stt", self.job.id, self.their_workspace):
            self.assertNotIn(leaked, str(active))

    def test_the_owner_of_the_job_sees_it_whole(self):
        active = self.theirs.get("/api/status").json()["activeJob"]
        self.assertEqual((self.job.id, "stt"), (active["id"], active["kind"]))
        self.assertNotIn("otherWorkspace", active)

    def test_my_run_is_refused_without_naming_their_job(self):
        with store.use_workspace(self.mine.workspace_id):
            with self.assertRaises(Exception) as caught:
                deps.submit("render", "clip 1", lambda: None)
        self.assertEqual(409, caught.exception.status_code)
        detail = caught.exception.detail
        self.assertIn("다른 팀", detail)
        for leaked in (SECRET_NAME, "source 41", "stt"):
            self.assertNotIn(leaked, detail)

    def test_their_own_second_run_still_names_it(self):
        with store.use_workspace(self.their_workspace):
            with self.assertRaises(Exception) as caught:
                deps.submit("render", "clip 1", lambda: None)
        self.assertIn("stt", caught.exception.detail)

    def test_their_job_is_not_in_my_job_list_or_lookup(self):
        self.assertEqual(404, self.mine.get(f"/api/jobs/{self.job.id}").status_code)
        self.assertNotIn(self.job.id, self.mine.get("/api/jobs").text)


class AdoptTest(unittest.TestCase):
    """워크스페이스 폴더가 생기기 전의 파일을 기본 워크스페이스로 한 번 옮긴다(`media.adopt`)."""

    WS = "01a22caa-dad6-7763-bea2-13a3888a5e94"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg = make_config(self.root)
        (self.cfg.source_root).mkdir(parents=True)
        (self.cfg.work_root / "clips").mkdir(parents=True)
        (self.cfg.source_root / "old.mp4").write_bytes(b"a")
        (self.cfg.work_root / "source4_chunk0.wav").write_bytes(b"b")
        (self.cfg.work_root / "clips" / "c1.mp4").write_bytes(b"c")

    def home(self, root: Path) -> Path:
        return root / "w" / self.WS

    def test_old_files_keep_their_relative_paths_under_the_workspace(self):
        self.assertEqual({"moved": 3, "skipped": 0}, media.adopt(self.cfg, self.WS))
        # 🔴 DB 의 상대경로를 고치지 않는다 — 같은 상대경로가 워크스페이스 폴더 아래에서 읽혀야 한다.
        with store.use_workspace(self.WS):
            self.assertEqual(b"a", self.cfg.source_file("old.mp4").read_bytes())
            self.assertEqual(b"b", self.cfg.work_file("source4_chunk0.wav").read_bytes())
            self.assertEqual(b"c", self.cfg.work_file("clips/c1.mp4").read_bytes())
        self.assertEqual(["w"], [p.name for p in self.cfg.source_root.iterdir()])
        self.assertEqual(["w"], [p.name for p in self.cfg.work_root.iterdir()])

    def test_it_happens_once(self):
        media.adopt(self.cfg, self.WS)
        # 나중에 운영자가 뿌리에 올려 둔 파일은 조용히 어느 워크스페이스로도 들어가지 않는다.
        (self.cfg.source_root / "later.mp4").write_bytes(b"x")
        self.assertEqual({"moved": 0, "skipped": 0}, media.adopt(self.cfg, self.WS))
        self.assertTrue((self.cfg.source_root / "later.mp4").exists())
        self.assertFalse((self.home(self.cfg.source_root) / "later.mp4").exists())

    def test_it_does_not_overwrite(self):
        self.home(self.cfg.source_root).mkdir(parents=True)
        (self.home(self.cfg.source_root) / "old.mp4").write_bytes(b"new")
        result = media.adopt(self.cfg, self.WS)
        self.assertEqual(1, result["skipped"])
        self.assertEqual(b"new", (self.home(self.cfg.source_root) / "old.mp4").read_bytes())
        self.assertEqual(b"a", (self.cfg.source_root / "old.mp4").read_bytes())

    def test_a_server_without_workspaces_waits_when_files_exist(self):
        self.assertEqual({"moved": 0, "skipped": 0}, media.adopt(self.cfg, None))
        self.assertTrue((self.cfg.source_root / "old.mp4").exists())
        # 표시를 남기지 않았다 — 첫 워크스페이스가 생긴 뒤의 기동에서 옮긴다.
        self.assertEqual(3, media.adopt(self.cfg, self.WS)["moved"])

    def test_a_fresh_install_is_marked_done(self):
        empty = make_config(self.root / "fresh")
        empty.source_root.mkdir(parents=True)
        empty.work_root.mkdir(parents=True)
        media.adopt(empty, None)
        (empty.source_root / "later.mp4").write_bytes(b"x")
        self.assertEqual({"moved": 0, "skipped": 0}, media.adopt(empty, self.WS))


if __name__ == "__main__":
    unittest.main()
