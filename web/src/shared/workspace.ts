// 지금 보고 있는 워크스페이스 — 주소가 정한다(`/studio/w/<id>/…`, 결정 8).
//
// API 주소(`/api/w/<id>/…`)와 화면 주소(`/studio/w/<id>/…`)가 같은 값을 읽는다. 컨텍스트가 아니라 모듈 값인
// 이유: `request()` 는 컴포넌트 밖에서 불린다(api.ts 의 함수 60여 개) — 호출마다 id 를 인자로 넘기면 반드시
// 빠뜨리는 곳이 생긴다. 값을 넣는 곳은 하나다(StudioApp 의 WorkspaceScope, 자식을 그리기 전에 넣는다).
//
// 🔴 이 값은 **안내**다. 남의 워크스페이스 id 를 주소에 적어도 서버가 404 로 답한다(http/deps.require_member).

let current: string | null = null;

export function setWorkspace(id: string | null): void {
	current = id;
}

export function currentWorkspace(): string | null {
	return current;
}

/** 주소에서 워크스페이스 id 를 읽는다. `/studio/w/<id>/…` 가 아니면 null. */
export function workspaceInPath(pathname: string): string | null {
	const match = /^\/studio\/w\/([^/]+)/.exec(pathname);
	return match ? match[1] : null;
}

/**
 * 워크스페이스 안의 화면 주소. `studioPath("/sources/3")` → `/studio/w/<id>/sources/3`.
 * 워크스페이스가 없는 자리(로그인 직후 · 소속이 없는 계정)에서는 `/studio` 로 떨어진다 — 거기서 갈 곳을 다시 정한다.
 */
export function studioPath(rest = ""): string {
	return current ? `/studio/w/${current}${rest}` : "/studio";
}

/** 워크스페이스 밖의 API. 계정(`/api/me/**`)과 유튜브 콜백은 주소에 워크스페이스가 없다(backend http/account.py). */
function outside(path: string): boolean {
	const bare = path.split("?", 1)[0];
	// 🔴 칸 단위로 본다. 글자 접두사로 보면 `/api/media` 가 `/api/me` 에 걸린다(테스트 지원 코드가 그렇게 틀렸다, 2026-12-01).
	return bare === "/api/me" || bare.startsWith("/api/me/") || bare.startsWith("/api/w/") || bare.startsWith("/api/youtube/callback");
}

/** `/api/sources` → `/api/w/<id>/sources`. `<video src>` 처럼 `request()` 를 안 거치는 주소도 이걸 쓴다. */
export function scoped(path: string): string {
	if (!path.startsWith("/api/") || outside(path) || current === null) {
		return path;
	}
	return `/api/w/${current}${path.slice("/api".length)}`;
}
