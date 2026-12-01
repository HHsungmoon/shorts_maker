import { request } from "../shared/client";

// 계정 · 세션 API(backend `http/server.py` 의 `/auth/**` 와 `http/account.py` 의 `/api/me/**`).
// 🔴 응답 어디에도 비밀번호 해시 · 세션 토큰이 없다. 세션은 httpOnly 쿠키라 JS 가 읽지 못한다.

/** 소속마다 따로인 역할. 🔴 화면이 이걸로 버튼을 막지만 **안내**다 — 울타리는 서버가 메서드로 가른다(http/deps.py). */
export type WorkspaceRole = "owner" | "editor" | "viewer";

export interface Membership {
	id: string;
	name: string;
	role: WorkspaceRole;
}

export interface Me {
	id: string;
	name: string;
	/** 둘러보기 계정은 이메일이 없다. */
	email: string | null;
	/** [둘러보기] 로 들어온 계정. 어느 워크스페이스에서도 읽기만 한다. */
	guest: boolean;
}

/** 가입 문이 어떻게 열려 있나. `invite` 는 초대 링크로만, `code` 는 가입 코드를 아는 사람, `open` 은 누구나. */
export type SignupMode = "invite" | "code" | "open";

export interface AuthState {
	authenticated: boolean;
	user: Me | null;
	/** 내가 속한 워크스페이스만. */
	workspaces: Membership[];
	signup: SignupMode;
	/** [둘러보기] 버튼을 띄울까. `/auth/me` 만 준다 — 로그인 · 가입 응답에는 없다. */
	guestAvailable?: boolean;
}

export interface InvitePreview {
	workspace: string;
	role: WorkspaceRole;
	expires_at: string;
}

export function fetchAuthState(): Promise<AuthState> {
	return request<AuthState>("/auth/me");
}

export function signIn(email: string, password: string): Promise<AuthState> {
	return request<AuthState>("/auth/login", { method: "POST", body: { email, password } });
}

export function signUp(form: {
	email: string;
	name: string;
	password: string;
	code?: string;
	invite?: string;
}): Promise<AuthState> {
	return request<AuthState>("/auth/signup", { method: "POST", body: form });
}

export function lookAround(): Promise<AuthState> {
	return request<AuthState>("/auth/guest", { method: "POST" });
}

export function signOut(): Promise<{ ok: boolean }> {
	return request<{ ok: boolean }>("/auth/logout", { method: "POST" });
}

/** 초대 링크가 가리키는 곳(이름과 역할만). 🔴 토큰은 본문으로 보낸다 — 주소에 실으면 접근 로그에 남는다. */
export function previewInvite(token: string): Promise<InvitePreview> {
	return request<InvitePreview>("/auth/invite", { method: "POST", body: { token } });
}

export function acceptInvite(token: string): Promise<Membership> {
	return request<Membership>("/api/me/invites/accept", { method: "POST", body: { token } });
}

export function resetPassword(token: string, password: string): Promise<{ ok: boolean }> {
	return request<{ ok: boolean }>("/auth/reset", { method: "POST", body: { token, password } });
}

export function createWorkspace(name: string): Promise<Membership> {
	return request<Membership>("/api/me/workspaces", { method: "POST", body: { name } });
}
