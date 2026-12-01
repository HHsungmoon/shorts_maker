import { useState } from "react";
import { Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import { AuthProvider, useAuth } from "./AuthContext";
import { createWorkspace } from "./authApi";
import { DeniedToast } from "./components/DeniedToast";
import { InvitePage, ResetPage } from "./LinkPages";
import { LoginPage } from "./LoginPage";
import { PromptsPage } from "./PromptsPage";
import { SettingsPage } from "./SettingsPage";
import { SourcePage } from "./SourcePage";
import { StudioHome } from "./StudioHome";
import { PRODUCT_NAME } from "../shared/brand";
import { setWorkspace } from "../shared/workspace";

// 주소가 세 층이다(2026-12-01, 결정 8):
//   /studio/invite · /studio/reset   링크로 들어오는 화면. 로그인 여부와 무관하게 열린다
//   /studio                          갈 곳을 정한다 — 마지막에 쓴(없으면 첫) 워크스페이스로 보낸다
//   /studio/w/<id>/…                 워크스페이스 안. 영상 · 탭 · 숏폼 편집이 그 아래 주소를 갖는다
//
// 로그인 화면은 여전히 라우트가 아니다. 그 전환은 URL 이 아니라 **인증 상태**가 결정한다 —
// 로그인 화면에 주소를 주면 공유·북마크가 가능해지는데 그건 의미가 없다.

/** 마지막에 쓴 워크스페이스. 이 브라우저의 편의일 뿐이다 — 없거나 막혀 있어도 첫 워크스페이스로 간다. */
const LAST = "clipq-workspace";

function recall(): string | null {
	try {
		return localStorage.getItem(LAST);
	} catch {
		return null;
	}
}

function remember(id: string): void {
	try {
		localStorage.setItem(LAST, id);
	} catch {
		// 저장소가 막힌 브라우저. 다음에 첫 워크스페이스로 갈 뿐이다.
	}
}

/** 속한 워크스페이스가 없는 계정(나갔거나 내보내졌다). 하나 만들거나 초대를 기다린다. */
function NoWorkspace() {
	const { user, signOut, refresh } = useAuth();
	const navigate = useNavigate();
	const [name, setName] = useState("");
	const [error, setError] = useState<string | null>(null);
	const [busy, setBusy] = useState(false);

	async function submit(event: React.FormEvent) {
		event.preventDefault();
		setBusy(true);
		setError(null);
		try {
			const made = await createWorkspace(name);
			await refresh();
			navigate(`/studio/w/${made.id}`, { replace: true });
		} catch (e: unknown) {
			setError(e instanceof Error ? e.message : String(e));
		} finally {
			setBusy(false);
		}
	}

	return (
		<div className="login">
			<form className="login__card" onSubmit={submit}>
				<h1 className="login__title">{PRODUCT_NAME}</h1>
				<p style={{ margin: 0, textAlign: "center" }}>
					{user?.guest ? "지금은 둘러볼 수 있는 워크스페이스가 없습니다." : "속한 워크스페이스가 없습니다."}
				</p>
				{!user?.guest && (
					<>
						<p className="sm-meta" style={{ margin: 0, textAlign: "center" }}>
							초대 링크를 받았으면 그 링크를 여세요. 새로 시작하려면 워크스페이스를 만듭니다.
						</p>
						<div className="field">
							<label className="field__label" htmlFor="workspace-name">
								워크스페이스 이름
							</label>
							<input
								id="workspace-name"
								className="field__input"
								value={name}
								maxLength={60}
								onChange={(event) => setName(event.target.value)}
							/>
						</div>
						{error && <p className="login__error">{error}</p>}
						<button type="submit" className="button button--primary" disabled={busy || name.trim().length === 0}>
							{busy ? "만드는 중…" : "만들기"}
						</button>
					</>
				)}
				<button type="button" className="button" onClick={() => void signOut()}>
					로그아웃
				</button>
			</form>
		</div>
	);
}

/** `/studio` 와 워크스페이스 없는 옛 주소(`/studio/sources/3`). 갈 워크스페이스를 정해 그 아래로 보낸다. */
function Landing() {
	const { workspaces } = useAuth();
	const { pathname, search } = useLocation();
	if (workspaces.length === 0) {
		return <NoWorkspace />;
	}
	const last = recall();
	const target = workspaces.find((w) => w.id === last) ?? workspaces[0];
	// 옛 북마크의 뒷부분을 살린다. 그 영상이 이 워크스페이스에 없으면 영상 화면이 "없다" 고 말한다.
	const rest = pathname.replace(/^\/studio\/?/, "");
	// 🔴 replace 다 — 기록에 남기면 뒤로가기가 이 주소로 돌아와 다시 튕긴다.
	return <Navigate to={`/studio/w/${target.id}${rest ? `/${rest}` : ""}${search}`} replace />;
}

/** 워크스페이스 안. 주소의 id 를 API · 링크가 읽는 자리에 넣고 그 아래 화면을 그린다. */
function WorkspaceScope() {
	const { workspaceId } = useParams();
	const { workspace } = useAuth();
	// 🔴 내가 속하지 않은 id(남의 것 · 오타 · 나간 곳)는 서버가 어차피 404 다. 깨진 화면 대신 내 곳으로 보낸다.
	if (!workspaceId || workspace === null) {
		return <Navigate to="/studio" replace />;
	}
	// 🔴 자식을 그리기 **전에** 넣는다. 자식의 첫 요청이 이 값으로 주소를 짓는다(shared/workspace.ts).
	setWorkspace(workspaceId);
	remember(workspaceId);
	return (
		// key: 워크스페이스를 바꾸면 아래 화면을 통째로 새로 만든다 — 앞 워크스페이스의 목록 · 잡 상태가 남지 않게.
		<Routes key={workspaceId}>
			<Route index element={<StudioHome />} />
			{/* 영상 화면은 탭이 넷이고 그 탭도 주소다(`/sources/3/questions`). 탭 라우트는
			    SourcePage 안에 있다 — 네 탭이 같은 상태·파생값을 나눠 쓰기 때문에 그걸 들고 있는
			    쪽이 자식을 직접 그려야 한다. 그래서 여기는 `/*` 로 뒤를 열어만 준다. */}
			{/* 워크스페이스 전체에 걸리는 설정이라 영상 페이지 안이 아니라 홈과 같은 높이에 둔다. */}
			<Route path="prompts" element={<PromptsPage />} />
			{/* 내 계정과 이 워크스페이스(멤버 · 초대). 워크스페이스 안에 두는 이유: 멤버 · 초대가 "어느 워크스페이스의" 것이다. */}
			<Route path="settings" element={<SettingsPage />} />
			<Route path="sources/:sourceId/*" element={<SourcePage />} />
			<Route path="*" element={<p className="state">없는 페이지입니다.</p>} />
		</Routes>
	);
}

function Gate() {
	const { status } = useAuth();

	// 첫 확인이 끝나기 전에 로그인 화면을 그리면 새로고침마다 화면이 번쩍인다.
	if (status === "checking") {
		return <p className="state">불러오는 중…</p>;
	}
	// 🔴 App.tsx 가 이 트리를 `/studio/*` 에 걸어 두므로 여기 경로는 상대경로다 — 앞에 `/` 를 붙이면
	// 어느 것도 매치되지 않는다. <Link to> 는 반대로 절대경로를 쓴다(shared/workspace.studioPath).
	return (
		<>
			{/* 거절 안내는 화면이 아니라 트리 루트에 있다 — 어느 화면에서 눌렀든 같은 자리에 뜬다. */}
			<DeniedToast />
			<Routes>
				{/* 링크로 들어오는 둘은 로그인 여부를 스스로 다룬다(LinkPages.tsx). */}
				<Route path="invite" element={<InvitePage />} />
				<Route path="reset" element={<ResetPage />} />
				{status !== "in" ? (
					<Route path="*" element={<LoginPage />} />
				) : (
					<>
						<Route path="w/:workspaceId/*" element={<WorkspaceScope />} />
						<Route path="*" element={<Landing />} />
					</>
				)}
			</Routes>
		</>
	);
}

export default function StudioApp() {
	return (
		<AuthProvider>
			<Gate />
		</AuthProvider>
	);
}
