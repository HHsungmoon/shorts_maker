import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "./AuthContext";
import { acceptInvite, previewInvite, resetPassword } from "./authApi";
import type { InvitePreview } from "./authApi";
import { LoginPage, PASSWORD_MIN, ROLE_LABEL } from "./LoginPage";
import { PRODUCT_NAME } from "../shared/brand";

// 링크로 들어오는 두 화면 — 초대 수락(`/studio/invite#<토큰>`)과 비밀번호 재설정(`/studio/reset#<토큰>`).
//
// 🔴 토큰은 주소의 `#` 뒤에 있다. `#` 뒤는 서버로 가지 않는다 — 접근 로그 · 앞단 · Referer 에 남지 않는다.
// 화면은 그것을 읽어 **요청 본문**으로만 보낸다.

/**
 * 주소의 `#` 뒤에서 토큰을 읽고 주소에서 지운다.
 * 지우는 이유: 화면을 띄워 둔 채 자리를 비우거나 화면을 공유하면 주소창의 토큰이 그대로 보인다.
 * 🔴 useState 초기값으로 한 번만 읽는다 — 지운 뒤 다시 렌더돼도 토큰을 잃지 않는다.
 */
function useLinkToken(): string {
	const [token] = useState(() => window.location.hash.slice(1));
	useEffect(() => {
		if (window.location.hash) {
			window.history.replaceState(null, "", window.location.pathname);
		}
	}, []);
	return token;
}

function Card({ children }: { children: React.ReactNode }) {
	return (
		<div className="login">
			<div className="login__card">
				<h1 className="login__title">{PRODUCT_NAME}</h1>
				{children}
			</div>
		</div>
	);
}

export function InvitePage() {
	const { status, user, refresh, signOut } = useAuth();
	const navigate = useNavigate();
	const token = useLinkToken();
	const [preview, setPreview] = useState<InvitePreview | null>(null);
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);

	useEffect(() => {
		if (!token) {
			setError("초대 링크가 온전하지 않습니다. 받은 링크를 통째로 다시 열어 주세요.");
			return;
		}
		let active = true;
		previewInvite(token).then(
			(found) => active && setPreview(found),
			(e: unknown) => active && setError(e instanceof Error ? e.message : String(e)),
		);
		return () => {
			active = false;
		};
	}, [token]);

	if (error && !preview) {
		return (
			<Card>
				<p className="login__error">{error}</p>
				<Link to="/studio" className="button">
					{PRODUCT_NAME} 로 가기
				</Link>
			</Card>
		);
	}
	if (status === "checking" || !preview) {
		return <p className="state">불러오는 중…</p>;
	}
	// 계정이 없거나 로그인하지 않았다 — 가입(초대가 가입 문을 연다)이나 로그인을 먼저 한다.
	// 초대 토큰으로 가입하면 서버가 그 워크스페이스에 바로 넣는다(signup.register).
	if (status !== "in") {
		return (
			<LoginPage
				invite={{ token, preview }}
				// 초대로 가입하면 서버가 이미 그 워크스페이스에 넣었다 — 수락을 다시 묻지 않고 들여보낸다.
				onJoined={(workspaceId) => navigate(`/studio/w/${workspaceId}`, { replace: true })}
			/>
		);
	}

	async function accept() {
		setBusy(true);
		setError(null);
		try {
			const joinedNow = await acceptInvite(token);
			await refresh();
			navigate(`/studio/w/${joinedNow.id}`, { replace: true });
		} catch (e: unknown) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			setBusy(false);
		}
	}

	return (
		<Card>
			<p style={{ margin: 0, textAlign: "center" }}>
				<strong>{preview.workspace}</strong> 워크스페이스에 {ROLE_LABEL[preview.role]}(으)로 초대받았습니다.
			</p>
			<p className="sm-meta" style={{ margin: 0, textAlign: "center" }}>
				{user?.guest ? "둘러보기로는 수락할 수 없습니다. 로그아웃한 뒤 가입하거나 로그인하세요." : `${user?.name} 계정으로 들어갑니다.`}
			</p>
			{error && <p className="login__error">{error}</p>}
			{user?.guest ? (
				<button type="button" className="button button--primary" onClick={() => void signOut()}>
					로그아웃
				</button>
			) : (
				<button type="button" className="button button--primary" disabled={busy} onClick={() => void accept()}>
					{busy ? "확인 중…" : "수락"}
				</button>
			)}
			<Link to="/studio" className="login__link">
				나중에 하기
			</Link>
		</Card>
	);
}

export function ResetPage() {
	const token = useLinkToken();
	const { refresh } = useAuth();
	const [password, setPassword] = useState("");
	const [error, setError] = useState<string | null>(
		token ? null : "재설정 링크가 온전하지 않습니다. 받은 링크를 통째로 다시 열어 주세요.",
	);
	const [busy, setBusy] = useState(false);
	const [done, setDone] = useState(false);

	async function submit(event: React.FormEvent) {
		event.preventDefault();
		setBusy(true);
		setError(null);
		try {
			await resetPassword(token, password);
			setDone(true);
			// 서버가 **그 계정의** 세션을 전부 끊었다. 이 브라우저가 그 계정으로 로그인돼 있었으면 이제 로그아웃 상태다 —
			// 여기서 로그아웃을 부르지 않고 "나" 를 다시 읽는다. 링크가 다른 계정의 것이었으면 이 브라우저는 그대로 남는다.
			await refresh().catch(() => undefined);
		} catch (e: unknown) {
			setError(e instanceof Error ? e.message : String(e));
			setPassword("");
		} finally {
			setBusy(false);
		}
	}

	if (done) {
		return (
			<Card>
				<p style={{ margin: 0, textAlign: "center" }}>비밀번호를 바꿨습니다. 새 비밀번호로 로그인하세요.</p>
				<Link to="/studio" replace className="button button--primary">
					로그인
				</Link>
			</Card>
		);
	}
	return (
		<div className="login">
			<form className="login__card" onSubmit={submit}>
				<h1 className="login__title">{PRODUCT_NAME}</h1>
				<p className="sm-meta" style={{ textAlign: "center", marginTop: -8 }}>
					새 비밀번호를 정합니다. 바꾸면 로그인돼 있던 모든 기기에서 로그아웃됩니다.
				</p>
				<div className="field">
					<label className="field__label" htmlFor="new-password">
						새 비밀번호 ({PASSWORD_MIN}자 이상)
					</label>
					<input
						id="new-password"
						className="field__input"
						type="password"
						value={password}
						autoFocus
						autoComplete="new-password"
						onChange={(event) => setPassword(event.target.value)}
					/>
				</div>
				{error && <p className="login__error">{error}</p>}
				<button type="submit" className="button button--primary" disabled={busy || !token || password.length === 0}>
					{busy ? "확인 중…" : "비밀번호 바꾸기"}
				</button>
			</form>
		</div>
	);
}
