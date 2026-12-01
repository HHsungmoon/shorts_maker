import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";
import {
	fetchAuthState,
	lookAround as postLookAround,
	signIn as postSignIn,
	signOut as postSignOut,
	signUp as postSignUp,
} from "./authApi";
import type { AuthState, Me, Membership, SignupMode, WorkspaceRole } from "./authApi";
import { onForbidden, onUnauthorized } from "../shared/client";
import { workspaceInPath } from "../shared/workspace";

// 🔴 세션 쿠키가 httpOnly 라 JS 로는 읽을 수 없다 — 그게 목적이다(XSS 가 나도 세션이
// 바로 새지 않는다). 그래서 로그인 여부를 로컬에서 판단하지 않고 서버에 물어본다.
//
// 상태가 셋인 이유: 첫 확인이 끝나기 전에 "로그아웃"으로 단정하면 새로고침할 때마다
// 로그인 화면이 한 번 번쩍인다.
type Status = "checking" | "in" | "out";

/**
 * 읽기만 되는 사람(viewer · 둘러보기)이 막힌 것을 눌렀을 때의 문구.
 *
 * 🔴 여기(권한)에 둔다. 예전에는 잡 훅(useStudioJob)에 있었는데, 잡과 상관없는 자리(삭제·기준
 * 저장·클러스터 패널)도 같은 문구를 쓰면서 그쪽이 훅을 import 하는 이상한 의존이 생겼다.
 */
export const READ_ONLY_NOTICE = "보기 전용입니다. 이 동작은 편집 권한이 있는 멤버만 할 수 있습니다.";
const GUEST_NOTICE = "둘러보는 중입니다. 화면은 전부 볼 수 있고, 실행은 로그인한 멤버만 할 수 있습니다.";

interface AuthValue {
	status: Status;
	user: Me | null;
	/** 내가 속한 워크스페이스. */
	workspaces: Membership[];
	/** 주소가 가리키는 워크스페이스(`/studio/w/<id>/…`). 내가 속하지 않았거나 주소에 없으면 null. */
	workspace: Membership | null;
	/** 그 워크스페이스에서의 역할. 역할은 소속마다 따로다. */
	role: WorkspaceRole | null;
	/**
	 * 실행·발행·수정을 할 수 있는가(owner · editor).
	 *
	 * 🔴 이건 **안내용**이다. 진짜 경계는 서버에 있다(backend `http/deps.py` — 읽기 메서드 말고는 전부
	 * 거절). 화면이 미리 알리는 이유는 누를 수 없는 것을 누르게 두면 403 만 쌓이기 때문이다.
	 */
	canAct: boolean;
	/** 멤버 · 초대 · 유튜브 채널을 다룰 수 있는가(owner). */
	isOwner: boolean;
	signup: SignupMode;
	guestAvailable: boolean;
	/**
	 * 지금 보여줄 거절 안내. 서버가 준 403 이거나, 화면이 미리 막은 것이다.
	 * 🔴 한 곳에 모은다 — 화면마다 따로 알리면 어떤 버튼은 배너, 어떤 버튼은 아무 반응도 없게 된다.
	 */
	denied: string | null;
	/** 막힌 것을 눌렀다고 알린다. 기본 문구는 들어온 길에 맞춘다(둘러보기 · viewer). */
	refuse: (message?: string) => void;
	clearDenied: () => void;
	signIn: (email: string, password: string) => Promise<void>;
	/** 가입하고 로그인된 상태가 된다. 들어간 워크스페이스를 돌려준다 — 초대로 온 사람을 그리로 보낸다. */
	signUp: (form: { email: string; name: string; password: string; code?: string; invite?: string }) => Promise<Membership | null>;
	lookAround: () => Promise<void>;
	signOut: () => Promise<void>;
	/** 소속이 바뀐 뒤(초대 수락 · 워크스페이스 만들기) 서버에서 다시 읽는다. */
	refresh: () => Promise<void>;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
	const [status, setStatus] = useState<Status>("checking");
	const [user, setUser] = useState<Me | null>(null);
	const [workspaces, setWorkspaces] = useState<Membership[]>([]);
	const [signup, setSignup] = useState<SignupMode>("invite");
	const [guestAvailable, setGuestAvailable] = useState(false);
	const [denied, setDenied] = useState<string | null>(null);
	const { pathname } = useLocation();

	// 로그인 · 가입 · 둘러보기 · `/auth/me` 가 같은 꼴을 준다(backend `_me`) — 받는 곳도 하나다.
	const apply = useCallback((state: AuthState) => {
		setUser(state.user);
		setWorkspaces(state.workspaces);
		setSignup(state.signup);
		if (state.guestAvailable !== undefined) {
			setGuestAvailable(state.guestAvailable);
		}
		setDenied(null);
		setStatus(state.authenticated ? "in" : "out");
	}, []);

	const refresh = useCallback(async () => {
		apply(await fetchAuthState());
	}, [apply]);

	useEffect(() => {
		let active = true;
		fetchAuthState()
			.then((state) => active && apply(state))
			// 서버가 죽어 있어도 화면은 떠야 한다. 로그인 화면에서 실패 이유를 보여준다.
			.catch(() => active && setStatus("out"));
		return () => {
			active = false;
		};
	}, [apply]);

	// 세션이 만료되면 아무 요청에서나 401 이 온다. 그 지점에서 한 번에 로그인 화면으로 되돌린다 —
	// 호출부마다 401 을 따로 처리하면 반드시 빠뜨리는 곳이 생긴다.
	useEffect(() => {
		onUnauthorized(() => setStatus("out"));
		return () => onUnauthorized(null);
	}, []);

	// 403 은 로그아웃이 아니다. 화면은 그대로 두고 왜 안 됐는지만 알린다.
	useEffect(() => {
		onForbidden(setDenied);
		return () => onForbidden(null);
	}, []);

	const guest = user?.guest ?? false;
	// 🔴 안정적인 함수여야 한다 — 이 값을 의존성에 넣는 useCallback 들이 매 렌더 다시 만들어진다.
	const refuse = useCallback(
		(message?: string) => setDenied(message ?? (guest ? GUEST_NOTICE : READ_ONLY_NOTICE)),
		[guest],
	);
	// 🔴 인라인 화살표로 두면 매 렌더 새 함수가 되고, 이걸 의존성에 넣은 토스트의 자동 닫기
	// 타이머가 그때마다 처음부터 다시 시작된다(= 영영 안 닫힌다).
	const clearDenied = useCallback(() => setDenied(null), []);

	const signIn = useCallback(
		async (email: string, password: string) => apply(await postSignIn(email, password)),
		[apply],
	);
	const signUp = useCallback(
		async (form: Parameters<typeof postSignUp>[0]) => {
			const state = await postSignUp(form);
			apply(state);
			return state.workspace ?? null;
		},
		[apply],
	);
	const lookAround = useCallback(async () => apply(await postLookAround()), [apply]);

	const signOut = useCallback(async () => {
		try {
			await postSignOut();
		} finally {
			// 서버 호출이 실패해도 화면은 로그아웃시킨다. 여기서 막으면 사용자가 빠져나갈 방법이 없다.
			setUser(null);
			setWorkspaces([]);
			setDenied(null);
			setStatus("out");
		}
	}, []);

	const workspaceId = workspaceInPath(pathname);
	const workspace = useMemo(
		() => workspaces.find((w) => w.id === workspaceId) ?? null,
		[workspaces, workspaceId],
	);
	const role = workspace?.role ?? null;

	return (
		<AuthContext.Provider
			value={{
				status,
				user,
				workspaces,
				workspace,
				role,
				// 둘러보기 계정은 소속의 역할과 무관하게 읽기만 한다(서버 `deps._identify`).
				canAct: !guest && (role === "owner" || role === "editor"),
				isOwner: !guest && role === "owner",
				signup,
				guestAvailable,
				denied,
				refuse,
				clearDenied,
				signIn,
				signUp,
				lookAround,
				signOut,
				refresh,
			}}
		>
			{children}
		</AuthContext.Provider>
	);
}

export function useAuth(): AuthValue {
	const value = useContext(AuthContext);
	if (!value) {
		throw new Error("useAuth 는 AuthProvider 안에서만 쓴다");
	}
	return value;
}
