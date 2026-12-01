import { useState } from "react";
import type { ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "./AuthContext";
import {
	changePassword,
	createInvite,
	createWorkspace,
	endOtherSessions,
	endSession,
	fetchInvites,
	fetchMembers,
	fetchSessions,
	leaveWorkspace,
	removeMember,
	renameMe,
	renameWorkspace,
	revokeInvite,
	setMemberRole,
} from "./authApi";
import type { CreatedInvite, DeviceSession, Invite, Member, WorkspaceRole } from "./authApi";
import { StudioBrand } from "./components/StudioChrome";
import { PASSWORD_MIN, ROLE_AS, ROLE_LABEL } from "./LoginPage";
import { useAsync } from "../shared/useAsync";
import { studioPath } from "../shared/workspace";
import "./settings.css";

// 설정 — 내 계정(이름 · 비밀번호 · 로그인된 기기)과 이 워크스페이스(이름 · 나가기 · 멤버 · 초대).
//
// 🔴 무엇이 보이는지는 역할이 정하지만 **안내**다. 멤버 · 초대는 관리 라우터(`/api/w/<id>/admin/**`)라 소유자가
// 아니면 읽기도 403 이다 — 그래서 소유자가 아닌 사람에게는 그 구역을 그리지 않는다(그리면 매번 403 토스트가 뜬다).
// 🔴 메일을 보내지 않는다. 초대 링크는 소유자가 여기서 복사해 전하고, 비밀번호 재설정 링크는 운영자가 CLI 로 뽑는다.

function when(iso: string): string {
	return new Date(iso).toLocaleString("ko-KR", { dateStyle: "short", timeStyle: "short" });
}

function message(e: unknown): string {
	return e instanceof Error ? e.message : String(e);
}

/**
 * 구역 하나의 "하는 중 · 됐다 · 안 됐다". 구역마다 따로 둔다 — 화면 맨 위에 하나만 두면 아래쪽 버튼을 누른
 * 사람 눈에 결과가 안 들어온다(DeniedToast 를 만든 이유와 같다).
 */
function useAction() {
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [done, setDone] = useState<string | null>(null);

	async function run(action: () => Promise<string | void>): Promise<boolean> {
		setBusy(true);
		setError(null);
		setDone(null);
		try {
			setDone((await action()) ?? null);
			return true;
		} catch (e: unknown) {
			setError(message(e));
			return false;
		} finally {
			setBusy(false);
		}
	}

	return { busy, error, done, run };
}

function Section({ title, hint, children }: { title: string; hint?: ReactNode; children: ReactNode }) {
	return (
		<section className="sm-panel st-section">
			<h2 className="st-section__title">{title}</h2>
			{hint && <p className="sm-meta st-section__hint">{hint}</p>}
			{children}
		</section>
	);
}

function Result({ state }: { state: { error: string | null; done: string | null } }) {
	if (state.error) {
		return <p className="st-result st-result--error">{state.error}</p>;
	}
	return state.done ? <p className="st-result">{state.done}</p> : null;
}

// ---------------------------------------------------------------- 내 계정

function AccountSection() {
	const { user, refresh } = useAuth();
	const [name, setName] = useState(user?.name ?? "");
	const naming = useAction();
	const [current, setCurrent] = useState("");
	const [next, setNext] = useState("");
	const password = useAction();
	// 비밀번호를 바꾸면 다른 기기가 끊긴다 — 아래 목록을 다시 읽는다.
	const [sessionsToken, setSessionsToken] = useState(0);

	return (
		<>
			<Section title="내 계정">
				<form
					className="st-form"
					onSubmit={(event) => {
						event.preventDefault();
						void naming.run(async () => {
							await renameMe(name);
							await refresh();
							return "이름을 바꿨습니다.";
						});
					}}
				>
					<div className="st-row">
						<span className="st-row__label">이메일</span>
						<span>{user?.email}</span>
					</div>
					<div className="st-row">
						<label className="st-row__label" htmlFor="st-name">
							이름
						</label>
						<input
							id="st-name"
							className="field__input st-input"
							value={name}
							maxLength={60}
							autoComplete="name"
							onChange={(event) => setName(event.target.value)}
						/>
						<button
							type="submit"
							className="button button--small"
							disabled={naming.busy || name.trim().length === 0 || name.trim() === user?.name}
						>
							저장
						</button>
					</div>
					<Result state={naming} />
				</form>
			</Section>

			<Section
				title="비밀번호"
				hint="바꾸면 다른 기기에서는 로그아웃됩니다. 이 기기는 그대로 남습니다."
			>
				<form
					className="st-form"
					onSubmit={(event) => {
						event.preventDefault();
						void password
							.run(async () => {
								const result = await changePassword(current, next);
								setSessionsToken((n) => n + 1);
								return result.endedSessions > 0
									? `비밀번호를 바꿨습니다. 다른 기기 ${result.endedSessions}곳에서 로그아웃했습니다.`
									: "비밀번호를 바꿨습니다.";
							})
							// 성공했든 아니든 입력은 비운다 — 틀린 비밀번호가 칸에 남아 있을 이유가 없다.
							.finally(() => {
								setCurrent("");
								setNext("");
							});
					}}
				>
					{/* 비밀번호 관리자가 어느 계정의 것인지 알게 한다(보이지 않는 사용자 이름 칸). */}
					<input type="text" autoComplete="username" value={user?.email ?? ""} readOnly hidden />
					<div className="st-row">
						<label className="st-row__label" htmlFor="st-current">
							지금 비밀번호
						</label>
						<input
							id="st-current"
							className="field__input st-input"
							type="password"
							value={current}
							autoComplete="current-password"
							onChange={(event) => setCurrent(event.target.value)}
						/>
					</div>
					<div className="st-row">
						<label className="st-row__label" htmlFor="st-next">
							새 비밀번호
						</label>
						<input
							id="st-next"
							className="field__input st-input"
							type="password"
							value={next}
							autoComplete="new-password"
							placeholder={`${PASSWORD_MIN}자 이상`}
							onChange={(event) => setNext(event.target.value)}
						/>
						<button
							type="submit"
							className="button button--small"
							disabled={password.busy || current.length === 0 || next.length === 0}
						>
							바꾸기
						</button>
					</div>
					<Result state={password} />
				</form>
			</Section>

			<SessionsSection token={sessionsToken} />
		</>
	);
}

function SessionsSection({ token }: { token: number }) {
	const { signOut } = useAuth();
	const [mine, setMine] = useState(0);
	const sessions = useAsync<DeviceSession[]>(fetchSessions, [token, mine], { keepPrevious: true });
	const action = useAction();
	const rows = sessions.data ?? [];

	return (
		<Section
			title="로그인된 기기"
			hint="이 계정으로 로그인해 둔 브라우저들입니다. 모르는 것이 있으면 끊고 비밀번호를 바꾸세요."
		>
			{sessions.error && <p className="st-result st-result--error">목록을 읽지 못했습니다.</p>}
			<ul className="st-list">
				{rows.map((row) => (
					<li key={row.id} className="st-list__row">
						<span className="st-list__main">
							{row.current ? <strong>이 기기</strong> : "다른 기기"}
							<span className="sm-meta">
								{" "}
								· 로그인 {when(row.created_at)} · 마지막 사용 {when(row.last_seen_at)}
							</span>
						</span>
						{row.current ? (
							<button type="button" className="button button--small" onClick={() => void signOut()}>
								로그아웃
							</button>
						) : (
							<button
								type="button"
								className="button button--small"
								disabled={action.busy}
								onClick={() =>
									void action.run(async () => {
										await endSession(row.id);
										setMine((n) => n + 1);
										return "그 기기를 로그아웃했습니다.";
									})
								}
							>
								끊기
							</button>
						)}
					</li>
				))}
			</ul>
			{rows.length > 1 && (
				<div className="sm-actions">
					<button
						type="button"
						className="button button--small"
						disabled={action.busy}
						onClick={() =>
							void action.run(async () => {
								const result = await endOtherSessions();
								setMine((n) => n + 1);
								return `다른 기기 ${result.endedSessions}곳에서 로그아웃했습니다.`;
							})
						}
					>
						다른 기기 모두 로그아웃
					</button>
				</div>
			)}
			<Result state={action} />
		</Section>
	);
}

// ---------------------------------------------------------------- 워크스페이스

function WorkspaceSection() {
	const { workspace, isOwner, user, refresh } = useAuth();
	const navigate = useNavigate();
	const [name, setName] = useState(workspace?.name ?? "");
	const naming = useAction();
	const leaving = useAction();
	const [fresh, setFresh] = useState("");
	const making = useAction();
	if (!workspace) {
		return null;
	}

	return (
		<>
			<Section title="이 워크스페이스">
				<form
					className="st-form"
					onSubmit={(event) => {
						event.preventDefault();
						void naming.run(async () => {
							await renameWorkspace(name);
							await refresh();
							return "이름을 바꿨습니다.";
						});
					}}
				>
					<div className="st-row">
						<label className="st-row__label" htmlFor="st-workspace">
							이름
						</label>
						{isOwner ? (
							<>
								<input
									id="st-workspace"
									className="field__input st-input"
									value={name}
									maxLength={60}
									onChange={(event) => setName(event.target.value)}
								/>
								<button
									type="submit"
									className="button button--small"
									disabled={naming.busy || name.trim().length === 0 || name.trim() === workspace.name}
								>
									저장
								</button>
							</>
						) : (
							<span>{workspace.name}</span>
						)}
					</div>
					<div className="st-row">
						<span className="st-row__label">내 역할</span>
						<span>
							{user?.guest ? "둘러보기" : ROLE_LABEL[workspace.role]}
							{!isOwner && !user?.guest && (
								<span className="sm-meta"> · 이름 · 멤버 · 초대 · 유튜브 채널은 소유자가 관리합니다</span>
							)}
						</span>
					</div>
					<Result state={naming} />
				</form>
				{!user?.guest && (
					<div className="st-danger">
						<button
							type="button"
							className="button button--small button--danger"
							disabled={leaving.busy}
							onClick={() => {
								// 🔴 되돌리려면 다시 초대받아야 한다. 안의 영상은 그대로 남는다 — 사라지는 것은 내 소속뿐이다.
								if (!window.confirm(`"${workspace.name}" 에서 나갑니다.\n다시 들어오려면 초대를 받아야 합니다.`)) {
									return;
								}
								void leaving.run(async () => {
									await leaveWorkspace(workspace.id);
									await refresh();
									// 남은 곳이 있으면 거기로, 없으면 "속한 워크스페이스가 없습니다" 로 간다(StudioApp.Landing).
									navigate("/studio", { replace: true });
								});
							}}
						>
							이 워크스페이스에서 나가기
						</button>
						<Result state={leaving} />
					</div>
				)}
			</Section>

			{!user?.guest && (
				<Section title="새 워크스페이스" hint="다른 팀 · 다른 채널의 작업을 따로 두는 공간입니다. 만든 사람이 소유자가 됩니다.">
					<form
						className="st-form"
						onSubmit={(event) => {
							event.preventDefault();
							void making.run(async () => {
								const made = await createWorkspace(fresh);
								await refresh();
								navigate(`/studio/w/${made.id}`);
							});
						}}
					>
						<div className="st-row">
							<label className="st-row__label" htmlFor="st-fresh">
								이름
							</label>
							<input
								id="st-fresh"
								className="field__input st-input"
								value={fresh}
								maxLength={60}
								onChange={(event) => setFresh(event.target.value)}
							/>
							<button type="submit" className="button button--small" disabled={making.busy || fresh.trim().length === 0}>
								만들기
							</button>
						</div>
						<Result state={making} />
					</form>
				</Section>
			)}
		</>
	);
}

// ---------------------------------------------------------------- 멤버 (소유자)

const ROLES: WorkspaceRole[] = ["owner", "editor", "viewer"];

function MembersSection() {
	const { user, refresh } = useAuth();
	const [token, setToken] = useState(0);
	const members = useAsync<Member[]>(fetchMembers, [token], { keepPrevious: true });
	const action = useAction();
	const rows = members.data ?? [];

	// 내 역할을 내리거나 나를 내보내면 이 구역을 볼 권한이 사라진다 — 목록을 다시 읽기 전에 "나" 부터 다시 읽는다.
	async function after(member: Member) {
		if (member.user_id === user?.id) {
			await refresh();
		} else {
			setToken((n) => n + 1);
		}
	}

	return (
		<Section
			title="멤버"
			hint="소유자는 전부(멤버 · 초대 · 유튜브 채널 포함), 편집자는 영상 작업 전부, 보기 전용은 읽기만 합니다. 소유자는 한 명 이상 있어야 합니다."
		>
			{members.error && <p className="st-result st-result--error">멤버 목록을 읽지 못했습니다.</p>}
			<ul className="st-list">
				{rows.map((member) => (
					<li key={member.user_id} className="st-list__row">
						<span className="st-list__main">
							<strong>{member.guest ? "둘러보기 계정" : member.name}</strong>
							{member.user_id === user?.id && <span className="sm-badge st-me">나</span>}
							<span className="sm-meta">
								{" "}
								{member.email ?? "입력 없이 들어오는 계정"} · {when(member.joined_at)} 부터
							</span>
						</span>
						{member.guest ? (
							// 둘러보기 계정은 누구나 들어온다 — 보기 전용 밖의 역할을 주면 서버가 거절한다.
							<span className="sm-meta">보기 전용</span>
						) : (
							<select
								className="st-select"
								aria-label={`${member.name} 의 역할`}
								value={member.role}
								disabled={action.busy}
								onChange={(event) => {
									const role = event.target.value as WorkspaceRole;
									void action.run(async () => {
										await setMemberRole(member.user_id, role);
										await after(member);
										return `${member.name} 님을 ${ROLE_AS[role]} 바꿨습니다.`;
									});
								}}
							>
								{ROLES.map((role) => (
									<option key={role} value={role}>
										{ROLE_LABEL[role]}
									</option>
								))}
							</select>
						)}
						<button
							type="button"
							className="button button--small button--danger"
							disabled={action.busy}
							onClick={() => {
								const who = member.guest ? "둘러보기 계정" : `${member.name} 님`;
								if (!window.confirm(`${who}을 이 워크스페이스에서 내보냅니다.\n계정은 남고 소속만 사라집니다.`)) {
									return;
								}
								void action.run(async () => {
									await removeMember(member.user_id);
									await after(member);
									return `${who}을 내보냈습니다.`;
								});
							}}
						>
							내보내기
						</button>
					</li>
				))}
			</ul>
			<Result state={action} />
		</Section>
	);
}

// ---------------------------------------------------------------- 초대 (소유자)

function inviteState(invite: Invite): string {
	if (invite.revoked_at) {
		return "거둠";
	}
	if (invite.used_count >= invite.max_uses) {
		return "사용함";
	}
	return invite.usable ? `${when(invite.expires_at)} 까지` : "만료";
}

function InvitesSection() {
	const [token, setToken] = useState(0);
	const invites = useAsync<Invite[]>(fetchInvites, [token], { keepPrevious: true });
	const [role, setRole] = useState<"editor" | "viewer">("editor");
	const [days, setDays] = useState(7);
	// 🔴 방금 만든 초대의 링크. 서버는 토큰을 이번 한 번만 준다 — 이 화면을 떠나면 다시 볼 길이 없다.
	const [made, setMade] = useState<CreatedInvite | null>(null);
	const [copied, setCopied] = useState(false);
	const action = useAction();
	const rows = invites.data ?? [];
	// 🔴 토큰은 `#` 뒤에 싣는다. `#` 뒤는 서버로 가지 않아 접근 로그 · 앞단 · Referer 에 남지 않는다.
	const link = made ? `${window.location.origin}/studio/invite#${made.token}` : "";

	async function copy() {
		try {
			await navigator.clipboard.writeText(link);
			setCopied(true);
		} catch {
			// 클립보드가 막힌 브라우저(권한 · http). 칸의 글자를 직접 골라 복사하면 된다 — 그래서 칸을 그대로 보여 준다.
			setCopied(false);
		}
	}

	return (
		<Section
			title="초대"
			hint="링크를 만들어 직접 전합니다(메일을 보내지 않습니다). 링크 하나는 한 사람이 한 번 씁니다. 소유자는 초대로 줄 수 없습니다 — 들어온 뒤에 위에서 올립니다."
		>
			<form
				className="st-form"
				onSubmit={(event) => {
					event.preventDefault();
					void action.run(async () => {
						setMade(await createInvite(role, days));
						setCopied(false);
						setToken((n) => n + 1);
					});
				}}
			>
				<div className="st-row">
					<label className="st-row__label" htmlFor="st-invite-role">
						역할
					</label>
					<select
						id="st-invite-role"
						className="st-select"
						value={role}
						onChange={(event) => setRole(event.target.value as "editor" | "viewer")}
					>
						<option value="editor">{ROLE_LABEL.editor}</option>
						<option value="viewer">{ROLE_LABEL.viewer}</option>
					</select>
					<select
						className="st-select"
						aria-label="링크가 살아 있는 기간"
						value={days}
						onChange={(event) => setDays(Number(event.target.value))}
					>
						<option value={1}>1일 동안</option>
						<option value={7}>7일 동안</option>
						<option value={30}>30일 동안</option>
					</select>
					<button type="submit" className="button button--small sm-go" disabled={action.busy}>
						초대 링크 만들기
					</button>
				</div>
			</form>

			{made && (
				<div className="st-link">
					<p className="st-link__note">
						<strong>지금 복사하세요.</strong> 이 링크는 다시 보여 드릴 수 없습니다 — 잃어버리면 거두고 새로 만듭니다.
					</p>
					<div className="st-link__row">
						<input
							className="field__input st-link__input"
							aria-label="초대 링크"
							value={link}
							readOnly
							onFocus={(event) => event.target.select()}
						/>
						<button type="button" className="button button--small" onClick={() => void copy()}>
							{copied ? "복사됨" : "복사"}
						</button>
						<button type="button" className="button button--small" onClick={() => setMade(null)}>
							닫기
						</button>
					</div>
				</div>
			)}

			{invites.error && <p className="st-result st-result--error">초대 목록을 읽지 못했습니다.</p>}
			{rows.length > 0 && (
				<ul className="st-list">
					{rows.map((invite) => (
						<li key={invite.id} className={`st-list__row${invite.usable ? "" : " st-list__row--over"}`}>
							<span className="st-list__main">
								{ROLE_LABEL[invite.role]}
								<span className="sm-meta">
									{" "}
									· {invite.created_by_name ?? "지워진 계정"} · {when(invite.created_at)} 에 만듦 · {inviteState(invite)}
								</span>
							</span>
							{invite.usable && (
								<button
									type="button"
									className="button button--small"
									disabled={action.busy}
									onClick={() =>
										void action.run(async () => {
											await revokeInvite(invite.id);
											if (made?.id === invite.id) {
												setMade(null);
											}
											setToken((n) => n + 1);
											return "초대를 거뒀습니다. 그 링크는 이제 쓸 수 없습니다.";
										})
									}
								>
									거두기
								</button>
							)}
						</li>
					))}
				</ul>
			)}
			<Result state={action} />
		</Section>
	);
}

// ---------------------------------------------------------------- 화면

export function SettingsPage() {
	const { user, isOwner } = useAuth();

	return (
		<div className="sm-shell">
			<header className="sm-bar sm-bar--plain">
				<StudioBrand />
				<div className="sm-bar__row">
					<h1 className="sm-bar__title">설정</h1>
					<span className="sm-bar__actions">
						<Link to={studioPath()} className="button button--small">
							영상 목록으로
						</Link>
					</span>
				</div>
			</header>
			<main className="sm-shell__main">
				<div className="st-body">
					{user?.guest ? (
						// 둘러보기 계정은 서버에 하나이고 방문자들이 함께 쓴다 — 이름도 비밀번호도 기기 목록도 방문자의 것이 아니다.
						<div className="notice">둘러보는 중에는 바꿀 수 있는 설정이 없습니다.</div>
					) : (
						<AccountSection />
					)}
					<WorkspaceSection />
					{isOwner && (
						<>
							<MembersSection />
							<InvitesSection />
						</>
					)}
				</div>
			</main>
		</div>
	);
}
