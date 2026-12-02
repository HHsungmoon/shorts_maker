// fetch 래퍼.
//
// admin-web 에서 가져오면서 세 가지가 사라졌다:
//   1. `ApiResponse<T>` 봉투 — Spring 이 씌우던 것이다. shorts_maker 는 값을 그대로 준다
//   2. Authorization 헤더와 refresh 토큰 회전 — 이제 httpOnly 세션 쿠키다
//   3. 오리진 분리 — 프론트를 FastAPI 가 같은 오리진에서 서빙하므로 base URL 이 없다
//
// 🔴 쿠키가 httpOnly 라 JS 는 로그인 여부를 볼 수 없다. 그래서 "만료됐는지"를 미리
// 판단하지 않고, 401 이 오면 그때 로그인 화면으로 되돌린다(onUnauthorized).

import { scoped } from "./workspace";

export class ApiError extends Error {
	readonly status: number;

	constructor(status: number, message: string) {
		super(message);
		this.name = "ApiError";
		this.status = status;
	}
}

let unauthorizedHandler: (() => void) | null = null;
let forbiddenHandler: ((message: string) => void) | null = null;

/** 세션이 끊겼을 때 부를 곳을 등록한다. AuthProvider 가 마운트되면서 채운다. */
export function onUnauthorized(handler: (() => void) | null): void {
	unauthorizedHandler = handler;
}

/**
 * 권한이 없어 거절당했을 때(403) 부를 곳.
 *
 * 🔴 401 과 뜻이 다르다. 401 은 "로그인하라" 고 403 은 "로그인은 됐는데 권한이 없다" 다.
 * viewer 나 둘러보기로 들어온 사람이 실행 버튼을 눌렀을 때 여기로 온다 — 화면마다 따로 처리하면
 * 반드시 빠뜨리는 곳이 생기므로 한 곳에서 알린다.
 */
export function onForbidden(handler: ((message: string) => void) | null): void {
	forbiddenHandler = handler;
}

// FastAPI 의 에러 본문은 {"detail": ...} 인데, 422(검증 실패)에서는 detail 이 객체 배열이다.
// 그대로 화면에 던지면 "[object Object]" 가 뜬다.
function messageFrom(payload: unknown, fallback: string): string {
	if (typeof payload !== "object" || payload === null || !("detail" in payload)) {
		return fallback;
	}
	const detail = (payload as { detail: unknown }).detail;
	if (typeof detail === "string") {
		return detail;
	}
	if (Array.isArray(detail)) {
		const parts = detail
			.map((item) =>
				typeof item === "object" && item !== null && "msg" in item
					? String((item as { msg: unknown }).msg)
					: null,
			)
			.filter((part): part is string => part !== null);
		if (parts.length > 0) {
			return parts.join(", ");
		}
	}
	return fallback;
}

interface RequestOptions {
	method?: string;
	body?: unknown;
	/** 파일을 본문 그대로 보낸다(시리즈 배지). Content-Type 은 파일의 것이다 — 서버가 첫 바이트로 다시 확인한다. */
	file?: Blob;
	/**
	 * 403 을 화면 위 토스트로 올리지 않는다 — 부른 폼이 그 자리에서 말한다.
	 * 권한이 없어서가 아니라 **입력이 틀려서** 오는 403 이 있다("지금 비밀번호가 맞지 않습니다"). 그것까지 토스트로
	 * 올리면 같은 문장이 폼과 화면 위에 두 번 뜬다. 🔴 권한 거절이 올 수 있는 요청에는 쓰지 않는다 — 거절 경로는 하나다.
	 */
	quietForbidden?: boolean;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
	const { method = "GET", body, file, quietForbidden = false } = options;

	// 워크스페이스 안의 API 는 여기서 접두사가 붙는다(shared/workspace.ts) — 호출부는 `/api/sources` 로만 적는다.
	const response = await fetch(scoped(path), {
		method,
		headers: file
			? { "Content-Type": file.type || "application/octet-stream" }
			: body === undefined
				? undefined
				: { "Content-Type": "application/json" },
		body: file ?? (body === undefined ? undefined : JSON.stringify(body)),
	});

	// 204 와 빈 본문에 대비한다 — .json() 이 던지면 에러 메시지가 엉뚱해진다.
	const payload: unknown = await response.json().catch(() => null);

	if (response.status === 401) {
		unauthorizedHandler?.();
		// 🔴 서버가 준 이유를 그대로 쓴다(2026-12-02). 401 은 둘이다 — 세션이 없을 때("로그인이 필요합니다")와 로그인 폼의
		// 불일치("이메일이나 비밀번호가 맞지 않습니다"). 문구를 여기서 하나로 덮어쓰던 동안에는 비밀번호를 틀린 사람이
		// 로그인 폼에서 "로그인이 필요합니다" 를 봤다.
		throw new ApiError(401, messageFrom(payload, "로그인이 필요합니다"));
	}

	if (response.status === 403) {
		const denied = messageFrom(payload, "이 동작을 할 권한이 없습니다");
		if (!quietForbidden) {
			forbiddenHandler?.(denied);
		}
		throw new ApiError(403, denied);
	}

	if (!response.ok) {
		throw new ApiError(response.status, messageFrom(payload, response.statusText));
	}
	return payload as T;
}
