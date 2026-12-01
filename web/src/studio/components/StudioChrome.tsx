import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "../AuthContext";
import { GutterPicker, ThemePicker } from "./ThemePicker";
import { LOGO_SRC, PRODUCT_NAME, REPO_NAME } from "../../shared/brand";
import { guideAttr } from "../guides/targets";
import { STAGE_LABEL } from "../useStudioJob";
import type { StudioJob } from "../useStudioJob";
import type { ShortsStatus } from "../types";
import "../shell.css";
import { studioPath } from "../../shared/workspace";

// 화면들이 함께 쓰는 머리와 배너. 잡 상태 자체는 useStudioJob 이 들고 있다.
// 홈 · 영상 화면 · 프롬프트는 상단바(shell.css)를 쓴다 — 첫 줄(StudioBrand)이 같고 둘째 줄부터 화면마다 다르다.

function elapsed(since: string): string {
	return `${Math.max(0, Math.round((Date.now() - new Date(since).getTime()) / 1000))}초`;
}

/**
 * 상단바 첫 줄 — 로고와 가이드 · 화면 설정 · 로그아웃. 홈과 영상 화면이 이 줄을 같이 쓴다(2026-11-15).
 * 홈이 옛 머리(가운데 1100px · 글자 제목)로 남아 있어서 영상 화면과 다른 서비스처럼 보였다.
 *
 * `onGuide` 를 준 화면에만 [가이드 보기] 가 뜬다. 안내가 없는 화면에 버튼을 두면 눌러도 아무 일이 없다 —
 * 안내는 홈 · 영상 화면의 탭마다 · 숏폼 편집 · 프롬프트에 있다(문구는 guides/*.ts).
 */
export function StudioBrand({ onGuide }: { onGuide?: () => void }) {
	const { user, workspace, workspaces, signOut } = useAuth();
	const navigate = useNavigate();
	return (
		<div className="sm-bar__brand">
			{/* 로고는 영상 목록(`/studio`)으로 간다. 첫 화면(`/`)은 2026-11-30 에 걷어냈다 — 지금 `/` 는 여기로 튕긴다. */}
			<Link to={studioPath()} className="sm-bar__home" title="영상 목록">
				<img src={LOGO_SRC} alt={`${PRODUCT_NAME} 영상 목록`} />
			</Link>
			<span className="sm-bar__account">
				{/* 🔴 보기 전용도 누른다. 서버의 무엇도 바꾸지 않고, 물어볼 사람 없이 들어온 방문자에게 가장 필요하다. */}
				{onGuide && (
					// 폰에서는 글자를 숨기고 그림만 남는다(shell.css) — 그때도 이름이 남게 aria-label 을 단다.
					<button
						type="button"
						className="button button--small sm-bar__guide"
						{...guideAttr("guide")}
						aria-label="가이드 보기"
						title="가이드 보기"
						onClick={onGuide}
					>
						<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
							<circle cx="12" cy="12" r="10" />
							<path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3" />
							<path d="M12 17h.01" />
						</svg>
						<span className="sm-bar__guide-label">가이드 보기</span>
					</button>
				)}
				{/* 폰에서는 숨긴다 — 여백 설정이 폰에서는 적용되지 않는다(styles.css). */}
				<span className="sm-bar__gutter">
					<GutterPicker />
				</span>
				<ThemePicker />
				{/* 전환기 — 속한 곳이 둘 이상일 때만 고를 것이 있다. 하나면 이름만 보인다.
				    고르면 그 워크스페이스의 홈으로 간다: 지금 보던 영상은 저쪽에 없다. */}
				{workspace &&
					(workspaces.length > 1 ? (
						<select
							className="sm-bar__workspace"
							aria-label="워크스페이스"
							value={workspace.id}
							onChange={(event) => navigate(`/studio/w/${event.target.value}`)}
						>
							{workspaces.map((w) => (
								<option key={w.id} value={w.id}>
									{w.name}
								</option>
							))}
						</select>
					) : (
						<span className="sm-bar__workspace sm-bar__workspace--only" title="워크스페이스">
							{workspace.name}
						</span>
					))}
				{/* 내 이름이 설정으로 가는 문이다(계정 · 멤버 · 초대). 둘러보기 계정은 바꿀 설정이 없어 글자만 둔다.
				    폰에서는 이름을 숨기고 그림만 남는다(shell.css) — 그때도 이름이 남게 aria-label 을 단다. */}
				{user &&
					(user.guest ? (
						<span className="sm-bar__user">둘러보기</span>
					) : (
						<Link
							to={studioPath("/settings")}
							className="button button--small sm-bar__settings"
							aria-label="설정"
							title="내 계정 · 워크스페이스 설정"
						>
							<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
								<circle cx="12" cy="8" r="4" />
								<path d="M4 21a8 8 0 0 1 16 0" />
							</svg>
							<span className="sm-bar__user">{user.name}</span>
						</Link>
					))}
				{/* 폰에서는 멤버의 [로그아웃] 을 숨긴다(shell.css) — 줄이 폰 폭을 넘친다. 설정 화면의 "이 기기 · 로그아웃" 이
				    같은 일을 한다. 둘러보기는 설정으로 가는 문이 없으므로 [나가기] 를 그대로 둔다. */}
				<button
					type="button"
					className={`button button--small${user?.guest ? "" : " sm-bar__logout"}`}
					onClick={signOut}
				>
					{user?.guest ? "나가기" : "로그아웃"}
				</button>
			</span>
		</div>
	);
}

/** 서버 상태·오류·잡 진행. 두 화면 모두 제목 바로 아래에 이 순서로 깐다. */
export function StudioBanners({
	status,
	studio,
	readonlyNotice = true,
}: {
	status: { data: ShortsStatus | null; error: Error | null };
	studio: StudioJob;
	/** 보기 전용 안내를 여기서 띄울까. 영상 화면은 상단바가 늘 보여주므로 끈다. */
	readonlyNotice?: boolean;
}) {
	const { job, jobBusy, foreignJob, error, notice } = studio;
	const { canAct } = useAuth();
	return (
		<>
			{/* 🔴 늘 보이게 둔다. 접어 두면 "왜 버튼이 안 먹지" 가 되고, 그게 심사 중에 일어나면
			    제품이 고장 난 것으로 보인다. */}
			{readonlyNotice && !canAct && (
				<div className="notice">
					보기 전용입니다. 화면은 전부 볼 수 있고 실행·발행·수정만 막혀 있습니다.
				</div>
			)}
			{/* 거절 안내는 여기 배너가 아니라 화면 위 토스트다(components/DeniedToast). 이 배너는
			    본문 맨 위라, 아래쪽 버튼을 누른 사람 눈에는 아무 일도 안 일어난 것처럼 보였다. */}
			{status.error && (
				<div className="notice">
					서버 상태를 읽지 못했습니다. {REPO_NAME} 가 떠 있는지 확인하세요 ({status.error.message}).
				</div>
			)}
			{status.data && !status.data.geminiKey && (
				<div className="notice">GEMINI_API_KEY 가 없어 4·5단계를 실행할 수 없습니다.</div>
			)}
			{error && <p className="state state--error">{error}</p>}
			{notice && <div className="notice">{notice}</div>}
			{jobBusy && job && (
				<div className="notice">
					{STAGE_LABEL[job.kind] ?? job.kind} 진행 중… ({elapsed(job.createdAt)} 경과) · 끝날 때까지
					다른 실행은 대기합니다
				</div>
			)}
			{/* 🔴 남이 돌리는 중. 이 배너가 없으면 "왜 내 것만 거절되지" 의 답이 화면 어디에도 없다 —
			    서버는 한 번에 하나만 받는다(409). **무엇이 언제부터**만 말한다.
			    🔴 다른 워크스페이스의 잡이면 서버가 무엇인지를 가린다(update_plan D21) — "언제부터" 만 남는다. */}
			{foreignJob && (
				<div className="notice">
					{foreignJob.otherWorkspace
						? "서버가 다른 팀의 작업을 처리하는 중…"
						: `다른 창에서 ${STAGE_LABEL[foreignJob.kind] ?? foreignJob.kind} 실행 중…`}{" "}
					({elapsed(foreignJob.createdAt)} 경과) · 한 번에 하나만 돌기 때문에 지금 실행을 누르면
					거절됩니다
				</div>
			)}
		</>
	);
}
