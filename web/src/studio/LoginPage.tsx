import { useState } from "react";
import { useAuth } from "./AuthContext";
import type { InvitePreview } from "./authApi";
import { PRODUCT_NAME } from "../shared/brand";

/** 서버 규칙과 같은 값(backend `accounts/passwords.MIN_LENGTH`). 🔴 안내용이다 — 검사는 서버가 한다. */
export const PASSWORD_MIN = 10;

export const ROLE_LABEL = { owner: "소유자", editor: "편집자", viewer: "보기 전용" } as const;
/** "…로 초대받았습니다" 의 조사까지 붙인 꼴. 받침에 따라 로 · 으로가 갈려서 따로 적어 둔다. */
export const ROLE_AS = { owner: "소유자로", editor: "편집자로", viewer: "보기 전용으로" } as const;

/**
 * 로그인과 가입. 한 화면의 두 모드다 — 주소가 없다(인증 상태가 정한다, StudioApp).
 *
 * `invite` 를 주면 초대 링크로 온 사람이다(InvitePage): 가입 코드 없이 가입하고 그 워크스페이스에 들어간다.
 * 로그인 쪽은 그대로다 — 들어온 뒤 InvitePage 가 수락을 묻는다.
 */
export function LoginPage({
	invite,
	onJoined,
}: {
	invite?: { token: string; preview: InvitePreview };
	/** 초대로 **가입**해서 그 워크스페이스에 들어갔다. 로그인 쪽은 부르지 않는다 — 그쪽은 들어온 뒤에 수락을 묻는다. */
	onJoined?: (workspaceId: string) => void;
}) {
	const { signIn, signUp, lookAround, signup, guestAvailable } = useAuth();
	// 가입 문이 닫혀 있으면(invite 모드 · 초대 없이 옴) 가입 화면으로 가는 길을 띄우지 않는다.
	const canSignUp = invite !== undefined || signup !== "invite";
	const [mode, setMode] = useState<"login" | "signup">(invite ? "signup" : "login");
	const [email, setEmail] = useState("");
	const [name, setName] = useState("");
	const [password, setPassword] = useState("");
	const [code, setCode] = useState("");
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);

	const needsCode = mode === "signup" && invite === undefined && signup === "code";

	async function run(action: () => Promise<void>) {
		setBusy(true);
		setError(null);
		try {
			await action();
		} catch (e: unknown) {
			// 서버가 이유를 구분해서 준다: 불일치(401) · 잠금(429) · 닫힌 가입 문(403) · 이미 있는 이메일(409).
			setError(e instanceof Error ? e.message : String(e));
			setPassword("");
		} finally {
			setBusy(false);
		}
	}

	function submit(event: React.FormEvent) {
		event.preventDefault();
		void run(async () => {
			if (mode === "login") {
				await signIn(email, password);
				return;
			}
			const joined = await signUp({
				email,
				name,
				password,
				code: needsCode ? code : undefined,
				invite: invite?.token,
			});
			if (invite && joined) {
				onJoined?.(joined.id);
			}
		});
	}

	const incomplete =
		email.trim().length === 0 ||
		password.length === 0 ||
		(mode === "signup" && (name.trim().length === 0 || (needsCode && code.length === 0)));

	return (
		<div className="login">
			<form className="login__card" onSubmit={submit}>
				<h1 className="login__title">{PRODUCT_NAME}</h1>
				<p className="sm-meta" style={{ textAlign: "center", marginTop: -8 }}>
					긴 영상에서 숏폼 클립을 뽑아냅니다
				</p>
				{invite && (
					<p className="notice" style={{ margin: 0 }}>
						<strong>{invite.preview.workspace}</strong>에 {ROLE_AS[invite.preview.role]} 초대받았습니다.{" "}
						{mode === "signup" ? "가입하면 바로 들어갑니다." : "로그인한 뒤 수락합니다."}
					</p>
				)}

				<div className="field">
					<label className="field__label" htmlFor="email">
						이메일
					</label>
					<input
						id="email"
						className="field__input"
						type="email"
						value={email}
						autoFocus
						autoComplete="username"
						onChange={(event) => setEmail(event.target.value)}
					/>
				</div>
				{mode === "signup" && (
					<div className="field">
						<label className="field__label" htmlFor="name">
							이름
						</label>
						<input
							id="name"
							className="field__input"
							type="text"
							value={name}
							autoComplete="name"
							onChange={(event) => setName(event.target.value)}
						/>
					</div>
				)}
				<div className="field">
					<label className="field__label" htmlFor="password">
						비밀번호{mode === "signup" && ` (${PASSWORD_MIN}자 이상)`}
					</label>
					<input
						id="password"
						className="field__input"
						type="password"
						value={password}
						// 브라우저 비밀번호 관리자가 저장 · 생성을 제안하게 둔다.
						autoComplete={mode === "login" ? "current-password" : "new-password"}
						onChange={(event) => setPassword(event.target.value)}
					/>
				</div>
				{needsCode && (
					<div className="field">
						<label className="field__label" htmlFor="code">
							가입 코드
						</label>
						<input
							id="code"
							className="field__input"
							type="password"
							value={code}
							autoComplete="off"
							onChange={(event) => setCode(event.target.value)}
						/>
					</div>
				)}

				{error && <p className="login__error">{error}</p>}

				<button type="submit" className="button button--primary" disabled={busy || incomplete}>
					{busy ? "확인 중…" : mode === "login" ? "로그인" : "가입"}
				</button>

				{canSignUp && (
					<button
						type="button"
						className="login__link"
						onClick={() => {
							setMode(mode === "login" ? "signup" : "login");
							setError(null);
						}}
					>
						{mode === "login" ? "계정이 없으면 가입" : "이미 계정이 있으면 로그인"}
					</button>
				)}
				{/* 입력 없이 들어오는 둘러보기 계정(서버에 하나). 어디서도 읽기만 한다 — 공개된 비밀번호가 없다. */}
				{guestAvailable && !invite && (
					<button type="button" className="button" disabled={busy} onClick={() => void run(lookAround)}>
						둘러보기
					</button>
				)}
				{mode === "login" && (
					// 메일을 보내지 않는다 — 재설정 링크는 운영자가 뽑아 전한다(`sm user reset-link`).
					<p className="sm-meta" style={{ textAlign: "center", margin: 0 }}>
						비밀번호를 잊었으면 운영자에게 재설정 링크를 요청하세요.
					</p>
				)}
			</form>
		</div>
	);
}
