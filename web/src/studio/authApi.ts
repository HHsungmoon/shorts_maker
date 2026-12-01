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
	/** 가입 응답에만 온다 — 방금 들어간 워크스페이스(초대받은 곳, 초대가 없었으면 자동으로 생긴 곳). */
	workspace?: Membership;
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

// ---------------------------------------------------------------- 설정 화면 — 내 계정(`/api/me/**`)

/** 로그인된 기기 하나. 🔴 토큰도 해시도 없다 — `id` 는 끊을 때 쓰는 이름일 뿐이다. */
export interface DeviceSession {
	id: string;
	created_at: string;
	last_seen_at: string;
	expires_at: string;
	/** 지금 이 브라우저의 세션. */
	current: boolean;
}

export function renameMe(name: string): Promise<Me> {
	return request<Me>("/api/me", { method: "PATCH", body: { name } });
}

/** 비밀번호를 바꾼다. 서버가 **다른 기기의 세션을 끊는다** — 이 기기는 남는다. 지금 비밀번호가 틀리면 403 이다. */
export function changePassword(current: string, next: string): Promise<{ ok: boolean; endedSessions: number }> {
	return request("/api/me/password", { method: "POST", body: { current, new: next }, quietForbidden: true });
}

export function fetchSessions(): Promise<DeviceSession[]> {
	return request<DeviceSession[]>("/api/me/sessions");
}

export function endSession(id: string): Promise<{ ok: boolean }> {
	return request(`/api/me/sessions/${id}`, { method: "DELETE" });
}

export function endOtherSessions(): Promise<{ ok: boolean; endedSessions: number }> {
	return request("/api/me/sessions", { method: "DELETE" });
}

/** 나간다. 계정은 남고 소속만 사라진다. 마지막 소유자는 나갈 수 없다(409). */
export function leaveWorkspace(id: string): Promise<{ ok: boolean }> {
	return request(`/api/me/workspaces/${id}`, { method: "DELETE" });
}

// ---------------------------------------------------------------- 설정 화면 — 워크스페이스 관리(`/api/w/<id>/admin/**`, 소유자만)
// 주소의 워크스페이스는 `request()` 가 붙인다(shared/workspace.ts). 소유자가 아니면 서버가 403 이다 — 읽기도.

export interface Member {
	user_id: string;
	name: string;
	/** 🔴 소유자 전용 응답에만 실린다. 둘러보기 계정은 이메일이 없다. */
	email: string | null;
	guest: boolean;
	role: WorkspaceRole;
	joined_at: string;
}

export interface Invite {
	id: string;
	role: WorkspaceRole;
	expires_at: string;
	max_uses: number;
	used_count: number;
	revoked_at: string | null;
	created_at: string;
	created_by_name?: string | null;
	/** 지금 쓸 수 있나(안 거뒀고 · 안 끝났고 · 덜 썼다). 목록에만 온다. */
	usable?: boolean;
}

/** 방금 만든 초대. 🔴 `token` 은 이 응답에만 있다 — 목록에는 없고 서버에도 해시만 남는다. */
export interface CreatedInvite extends Invite {
	token: string;
}

export function renameWorkspace(name: string): Promise<{ id: string; name: string }> {
	return request("/api/admin/workspace", { method: "PATCH", body: { name } });
}

export function fetchMembers(): Promise<Member[]> {
	return request<Member[]>("/api/admin/members");
}

export function setMemberRole(userId: string, role: WorkspaceRole): Promise<{ ok: boolean }> {
	return request(`/api/admin/members/${userId}`, { method: "PATCH", body: { role } });
}

export function removeMember(userId: string): Promise<{ ok: boolean }> {
	return request(`/api/admin/members/${userId}`, { method: "DELETE" });
}

export function fetchInvites(): Promise<Invite[]> {
	return request<Invite[]>("/api/admin/invites");
}

export function createInvite(role: "editor" | "viewer", days: number): Promise<CreatedInvite> {
	return request<CreatedInvite>("/api/admin/invites", { method: "POST", body: { role, days } });
}

export function revokeInvite(id: string): Promise<{ ok: boolean }> {
	return request(`/api/admin/invites/${id}`, { method: "DELETE" });
}
