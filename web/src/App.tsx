import { Suspense, lazy } from "react";
import type { ComponentType } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";

// 트리는 스튜디오(`/studio/**`) 하나다. 첫 화면(`/`)과 시청자(`/watch/**`)는 2026-11-30 에 걷어냈다
// (update_plan D17) — 시청자와 만나는 곳은 유튜브이고, 이 앱에는 로그인한 사람만 들어온다.
//
// 라우터를 계속 쓰는 이유: 영상 · 탭 · 숏폼 편집이 주소를 갖고, 뒤로가기가 동작해야 한다.
// lazy 도 그대로 둔다 — 아래 `lazyPage` 가 재배포 뒤 옛 조각 이름을 기억한 탭을 살린다.

/**
 * 조각을 못 받으면 페이지를 한 번 새로 불러온다.
 *
 * 🔴 재배포 전에 열어 둔 탭은 옛 index.html 이 적어 둔 **옛 해시의 조각 이름**을 기억한다. 그 탭에서
 * 화면을 넘어가다 이미 지워진 조각을 부르고, 실패한 lazy 는 화면을 하얗게 남겼다
 * — 새로고침해야만 나왔다(2026-10-24). 새로 불러오면 새 index.html 이 새 조각 이름을 준다.
 * 🔴 한 번만이다. 조각이 정말로 깨졌으면 무한 새로고침이 되므로, 이 탭에서 이미 한 번 했으면
 * 오류를 그대로 던진다(sessionStorage 표시는 성공하면 지운다).
 */
const RELOADED = "clipq-chunk-reload";

function lazyPage(load: () => Promise<{ default: ComponentType }>) {
	return lazy(() =>
		load().then(
			(module) => {
				try {
					sessionStorage.removeItem(RELOADED);
				} catch {
					// 저장소가 막힌 브라우저. 표시가 없으니 지울 것도 없다.
				}
				return module;
			},
			(error: unknown) => {
				let already = false;
				try {
					already = sessionStorage.getItem(RELOADED) !== null;
					sessionStorage.setItem(RELOADED, "1");
				} catch {
					// 저장소가 막히면 한 번만을 보장할 수 없다 — 새로고침하지 않고 오류를 낸다.
					already = true;
				}
				if (already) {
					throw error;
				}
				window.location.reload();
				// 새로고침이 끝날 때까지 "불러오는 중…" 에 머문다.
				return new Promise<never>(() => {});
			},
		),
	);
}

const StudioApp = lazyPage(() => import("./studio/StudioApp"));

export default function App() {
	return (
		<BrowserRouter>
			<Suspense fallback={<p className="state">불러오는 중…</p>}>
				<Routes>
					<Route path="/studio/*" element={<StudioApp />} />
					{/* `/` 와 모르는 주소는 스튜디오로 보낸다. 서버의 catch-all 이 어느 경로든 index.html 을
					    주므로(http/server.py 의 spa) 오타 주소와 옛 `/watch/…` 링크도 여기까지 온다.
					    🔴 replace 다 — 기록에 남기면 뒤로가기가 이 주소로 돌아와 다시 튕긴다. */}
					<Route path="*" element={<Navigate to="/studio" replace />} />
				</Routes>
			</Suspense>
		</BrowserRouter>
	);
}
