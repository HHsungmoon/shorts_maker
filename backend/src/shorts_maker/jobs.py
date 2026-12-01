"""잡 큐 (문서 §10 C2).

🔴 **동시 1건**을 정책이 아니라 구조로 강제한다 — 워커 스레드가 하나뿐이라 두 잡이
겹칠 수 없다. 영상 처리와 STT 는 CPU 를 다 먹어서, 동시에 돌면 API 응답이 같이 죽는다.

잡 상태는 메모리에만 있다. 프로세스가 죽으면 사라지지만 DB 의 결과물은 남는다 —
잡은 진행 표시용이고 정본은 언제나 DB 다.
"""

import contextvars
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable


@dataclass
class Job:
    id: str
    kind: str
    target: str
    status: str = "QUEUED"
    result: Any = None
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None
    # 어느 워크스페이스가 띄웠나(2026-11-30). 응답에는 싣지 않는다 — 잡 조회가 남의 잡을 걸러 내는 데만 쓴다.
    # CLI 는 큐를 거치지 않으므로 None 은 "워크스페이스 없이 띄운 잡"(테스트)뿐이다.
    workspace_id: str | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "createdAt": self.created_at,
            "finishedAt": self.finished_at,
        }

    def seen_from(self, workspace_id: str | None) -> dict:
        """`workspace_id` 의 사람에게 보이는 꼴(결정 13-A, update_plan D21).

        워커가 서버에 하나라 "지금 무엇인가 돌고 있다" 와 "언제부터" 는 모든 워크스페이스가 알아야 한다 — 그래야
        거절될 실행을 누르지 않는다. 🔴 무엇인지(종류 · 대상 · 결과 · 오류)는 띄운 팀의 것이다. 대상에는 영상 번호와
        파일 이름이 들어간다. 잡의 id 도 싣지 않는다 — 조회는 어차피 404 지만 줄 이유가 없다.
        """
        if self.workspace_id == workspace_id:
            return self.as_dict()
        return {
            "id": "", "kind": OTHER_WORKSPACE, "target": "", "status": self.status, "result": None, "error": None,
            "createdAt": self.created_at, "finishedAt": None, "otherWorkspace": True,
        }


# 다른 워크스페이스의 잡을 가렸을 때의 종류. 화면이 이 값으로 "다른 팀의 작업" 이라고 적는다.
OTHER_WORKSPACE = "other-workspace"


class Busy(RuntimeError):
    """이미 도는 잡이 있어 새 잡을 받지 않았다. `running` 이 그 잡이다."""

    def __init__(self, running: Job) -> None:
        super().__init__(f"이미 실행 중이다: {running.kind}({running.target})")
        self.running = running


class JobQueue:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shorts-worker")
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def submit(
        self, kind: str, target: str, fn: Callable[[], Any], exclusive: bool = True, workspace_id: str | None = None,
    ) -> Job:
        """잡을 띄운다. 이미 도는 잡이 있으면 `Busy` 다(2026-09-16).

        🔴 예전에는 무조건 받아 큐에 쌓았다. 워커가 하나뿐이라 안전하기는 했지만, 여러 명이
        같은 화면을 보는 상황에서는 **다섯 명이 각자 누른 다섯 개가 조용히 줄을 서고** 마지막
        사람은 몇 분 뒤에야 자기 결과를 본다. 무엇보다 그 사이 Gemini 하루 할당량이 탄다.
        거절하고 무엇이 돌고 있는지 말해 주는 편이 정직하다.

        🔴 검사와 등록이 **같은 락 안**이어야 한다. 밖에서 `active()` 로 보고 나서 넣으면 동시에
        누른 둘이 둘 다 통과한다 — 이 함수가 존재하는 이유가 바로 그 경합이다.
        """
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, target=target, workspace_id=workspace_id)
        with self._lock:
            if exclusive:
                running = self._active_locked()
                if running is not None:
                    raise Busy(running)
            self._jobs[job.id] = job
        # 🔴 컨텍스트를 **복사해** 워커로 넘긴다. 컨텍스트 변수는 스레드를 넘어가지 않아서, 그냥 넘기면 잡 안에서
        # 빌리는 연결에 워크스페이스가 없다(db/store.py) — 그 잡은 0행만 보고 INSERT 가 거절된다.
        # 잡을 띄운 요청의 워크스페이스가 그 잡의 워크스페이스다.
        context = contextvars.copy_context()
        self._executor.submit(context.run, self._run, job, fn)
        return job

    def _active_locked(self) -> Job | None:
        """부르는 쪽이 `self._lock` 을 쥔다."""
        for job in self._jobs.values():
            if job.status in ("QUEUED", "RUNNING"):
                return job
        return None

    def _run(self, job: Job, fn: Callable[[], Any]) -> None:
        with self._lock:
            job.status = "RUNNING"
        try:
            result = fn()
            with self._lock:
                job.status, job.result = "DONE", result
        except Exception as exc:
            with self._lock:
                job.status = "FAILED"
                job.error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        finally:
            with self._lock:
                job.finished_at = datetime.now(timezone.utc).isoformat()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 20, workspace_id: str | None = None) -> list[Job]:
        """최근 잡. `workspace_id` 를 주면 그 워크스페이스가 띄운 것만이다 — 화면의 잡 목록은 늘 그렇게 부른다."""
        with self._lock:
            jobs = [j for j in self._jobs.values() if workspace_id is None or j.workspace_id == workspace_id]
            return sorted(jobs, key=lambda j: j.created_at, reverse=True)[:limit]

    def active(self) -> Job | None:
        with self._lock:
            return self._active_locked()
