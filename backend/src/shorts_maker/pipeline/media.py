"""서버에 저장된 원본 영상 관리 — 목록·용량·삭제.

🔴 삭제는 **실제로 지운다.** 원본 한 편이 1.3GB 라 DB 행만 지우면 디스크는 그대로 차 있고,
정작 화면에서는 사라져서 아무도 눈치채지 못한다. 그래서 파생물까지 함께 지운다.
"""

import shutil
from dataclasses import dataclass
from pathlib import Path

import psycopg

from .. import config

VIDEO_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


class MediaError(RuntimeError):
    pass


@dataclass
class Removal:
    files: list[str]
    freed_bytes: int
    source_id: int | None


def resolve(cfg: config.Config, name: str) -> Path:
    """파일명을 SOURCE_DIR 안으로 가둔다.

    🔴 삭제 API 라 경로 탈출이 곧 임의 파일 삭제다. 이름에 구분자가 있으면 아예 거절한다.
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise MediaError(f"파일명이 올바르지 않다: {name!r}")
    root = cfg.source_dir.resolve()
    path = (root / name).resolve()
    if path.parent != root:
        raise MediaError(f"입력은 {root} 바로 아래여야 한다")
    return path


def disk_usage(cfg: config.Config) -> dict:
    """**이 워크스페이스가** 쓰는 양과 서버에 남은 자리.

    🔴 `sourcesBytes` · `workBytes` 는 자기 폴더만 센다. 디스크 전체의 크기와 쓴 양은 싣지 않는다(2026-12-01, update_plan D21) —
    전체에서 내 것을 빼면 다른 팀이 얼마나 쌓았는지가 나온다. 남은 자리(`freeBytes`)만은 준다: 꽉 차면 누구의 등록이든
    실패하므로 올리기 전에 알아야 한다. "지금 다른 팀의 잡이 돈다" 를 알리는 것과 같은 선이다 — 함께 쓰는 자원의
    상태는 알리고, 누가 무엇을 얼마나 인지는 알리지 않는다.
    """
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(cfg.work_dir)
    return {
        "freeBytes": usage.free,
        "sourcesBytes": sum(f.stat().st_size for f in _video_files(cfg)),
        "workBytes": sum(f.stat().st_size for f in cfg.work_dir.rglob("*") if f.is_file()),
    }


ADOPTED = ".adopted"


def adopt(cfg: config.Config, workspace_id: str | None) -> dict:
    """워크스페이스 폴더가 생기기 전의 파일(뿌리 바로 아래)을 `workspace_id` 의 폴더로 **한 번** 옮긴다(update_plan D21).

    기동 때 부른다(`server.serve`). 옛 파일은 전부 027 이 만든 "기본 워크스페이스" 의 것이다 — 그때는 워크스페이스가
    하나였다. DB 의 상대경로는 고치지 않는다: 경로의 기준이 뿌리에서 워크스페이스 폴더로 바뀌었고 파일도 같은
    만큼 옮겨져서 그대로 맞는다.

    🔴 한 번만이다. 옮긴 뒤 `w/.adopted` 를 남기고, 그것이 있으면 아무것도 하지 않는다 — 없으면 나중에 운영자가
    뿌리에 올려 둔 파일이 다음 기동 때 조용히 그 워크스페이스로 들어간다.
    🔴 같은 이름이 이미 있으면 덮지 않고 남긴다(옮긴 수와 남긴 수를 돌려준다). 같은 볼륨 안의 이름 바꾸기라 빠르다.
    워크스페이스가 아직 하나도 없는 서버(`workspace_id` 가 None)는 옮길 곳이 없다 — 뿌리가 비어 있으면(새 설치)
    표시만 남기고, 파일이 있으면 그대로 둔 채 다음 기동에 다시 본다.
    """
    moved = skipped = 0
    for root in (cfg.source_root, cfg.work_root):
        home = root / cfg.WORKSPACE_FOLDER
        marker = home / ADOPTED
        if marker.exists() or not root.is_dir():
            continue
        if workspace_id is None:
            if not any(e.name != cfg.WORKSPACE_FOLDER and not e.name.startswith(".") for e in root.iterdir()):
                home.mkdir(parents=True, exist_ok=True)
                marker.write_text("\n", encoding="utf-8")
            continue
        target = home / str(workspace_id)
        target.mkdir(parents=True, exist_ok=True)
        for entry in sorted(root.iterdir()):
            # 점으로 시작하는 것은 영상이 아니다 — `sources/.gitkeep` 은 레포가 들고 있는 파일이라 옮기면 삭제로 잡힌다.
            if entry.name == cfg.WORKSPACE_FOLDER or entry.name.startswith("."):
                continue
            if (target / entry.name).exists():
                skipped += 1
                continue
            entry.rename(target / entry.name)
            moved += 1
        marker.write_text(f"{workspace_id}\n", encoding="utf-8")
    return {"moved": moved, "skipped": skipped}


def _video_files(cfg: config.Config) -> list[Path]:
    if not cfg.source_dir.is_dir():
        return []
    return sorted(
        f for f in cfg.source_dir.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_SUFFIXES
    )


def listing(conn: psycopg.Connection, cfg: config.Config) -> list[dict]:
    """저장된 영상과, 그것이 등록된 원본인지를 함께 돌려준다.

    등록되지 않은 파일도 보여준다 — scp 로 올려두고 등록을 안 한 상태가 실제로 생기고,
    그 파일도 디스크를 먹는다.
    """
    registered = {
        cfg.source_file(row["path"]).name: dict(row)
        for row in conn.execute("select id, title, path, duration_sec, status from sources")
    }

    items = []
    for path in _video_files(cfg):
        source = registered.get(path.name)
        items.append(
            {
                "name": path.name,
                "sizeBytes": path.stat().st_size,
                "sourceId": source["id"] if source else None,
                "title": source["title"] if source else None,
                "durationSec": source["duration_sec"] if source else None,
            }
        )
    return items


def derived_paths(conn: psycopg.Connection, cfg: config.Config, source_id: int) -> list[Path]:
    """그 원본에서 파생된 파일 경로를 모은다. **DB 행을 지우기 전에** 불러야 한다.

    원본 삭제(delete) 와 청크 교체(ingest.add_chunk replace) 가 같이 쓴다 — 청크를 갈아끼우면
    발화·구간·클립이 전부 무효라 파일도 함께 치운다.
    """
    paths: list[Path] = []
    for row in conn.execute("select path from chunks where source_id = %s", (source_id,)):
        if row["path"]:
            paths.append(cfg.work_file(row["path"]))
    for row in conn.execute(
        """select cl.path from clips cl
           join segments sg on sg.id = cl.segment_id
           join chunks ch on ch.id = sg.chunk_id
           where ch.source_id = %s""",
        (source_id,),
    ):
        if row["path"]:
            clip_path = cfg.work_file(row["path"])
            paths.append(clip_path)
            # 자막 파일은 DB 에 없다 — 클립 경로에서 유도한다.
            paths.append(clip_path.with_suffix(".ass"))
    for row in conn.execute(
        """select sg.id from segments sg join chunks ch on ch.id = sg.chunk_id
           where ch.source_id = %s""",
        (source_id,),
    ):
        paths.append(cfg.work_dir / "previews" / f"segment{row['id']:04d}.mp4")
    return paths


def find_source_id(conn: psycopg.Connection, cfg: config.Config, path: Path) -> int | None:
    """정규화한 경로로 대조한다.

    🔴 문자열 비교로 하면 심볼릭 링크나 상대경로 차이만으로 못 찾고, 그 경우 **DB 행은 남고
    파일만 지워지는** 최악의 상태가 된다(테스트가 잡았다). 절대경로를 저장하던 시절엔 레포를
    옮기는 것만으로 이 상태가 됐다 — 지금은 상대경로라 source_dir 기준으로 되찾는다.
    """
    for row in conn.execute("select id, path from sources"):
        try:
            if cfg.source_file(row["path"]).resolve() == path:
                return row["id"]
        except OSError:
            continue
    return None


def remove_files(cfg: config.Config, targets: list[Path]) -> tuple[list[str], int]:
    """목록의 파일을 지우고 (지운 경로들, 확보한 바이트) 를 돌려준다.

    🔴 source_dir·work_dir 밖은 건드리지 않는다. DB 에 이상한 경로가 들어 있어도 여기서 막힌다.
    없는 파일은 조용히 건너뛴다 — 렌더 전 클립처럼 파일이 아직 없는 행이 정상적으로 있다.
    """
    removed: list[str] = []
    freed = 0
    work_root = cfg.work_dir.resolve()
    source_root = cfg.source_dir.resolve()
    for target in targets:
        try:
            resolved = target.resolve()
        except OSError:
            continue
        if not (resolved.is_relative_to(work_root) or resolved.is_relative_to(source_root)):
            continue
        if not resolved.is_file():
            continue
        freed += resolved.stat().st_size
        resolved.unlink()
        removed.append(str(resolved))
    return removed, freed


def delete(conn: psycopg.Connection, cfg: config.Config, name: str) -> Removal:
    path = resolve(cfg, name)
    source_id = find_source_id(conn, cfg, path)

    targets = [path]
    if source_id is not None:
        targets += derived_paths(conn, cfg, source_id)
        # DB 는 cascade 로 chunks·utterances·segments·runs·clips 까지 지운다.
        conn.execute("delete from sources where id = %s", (source_id,))
        conn.commit()

    removed, freed = remove_files(cfg, targets)
    return Removal(files=removed, freed_bytes=freed, source_id=source_id)
