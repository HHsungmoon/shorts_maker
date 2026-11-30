import { fetchStageCallBody, fetchUtterances } from "../api";
import { time } from "../../shared/format";
import { useState } from "react";
import { STAGE_LABEL } from "../useStudioJob";
import type { ShortsCost, ShortsStageCall, ShortsStageCallBody } from "../types";
import type { SourceView } from "../SourcePage";
import { guideAttr } from "../guides/targets";

/**
 * 기록 탭 — 작업 기록(전사·비용·단계). 뭔가 이상해 보일 때만 여는 자리라 전부 접어 둔다.
 *
 * 2026-11-30 까지는 맨 위에 우리 시청자 페이지의 퍼널(재생 → 완주 → 원본 이동)이 펼쳐져 있었다. 그 페이지와
 * 함께 걷어냈다 — 올린 숏폼의 성과는 [유튜브 성과] 탭이 말한다(tease §7-6).
 */
export function LogTab({ view }: { view: SourceView }) {
	const { data, act, chunks, hasChunks, utterances, transcript, setTranscript } = view;

	return (
		<>
			{data && (
				<>
					<h2 className="section-title">작업 기록</h2>

					<details className="sm-fold" {...guideAttr("log-transcript")}>
						<summary>전사 {utterances}발화</summary>
						{hasChunks && (
							<div className="sm-actions" style={{ margin: "12px 0" }}>
								{/* 조각별로 읽어 idx 순으로 잇는다. 발화 타임스탬프는 이미 원본 기준이라
								    이어 붙이는 것만으로 영상 하나의 전사가 된다. */}
								<button
									type="button"
									className="button button--small"
									onClick={() =>
										transcript
											? setTranscript(null)
											: act(async () =>
													setTranscript(
														(await Promise.all(chunks.map((c) => fetchUtterances(c.id)))).flat(),
													),
												)
									}
								>
									{transcript ? "닫기" : "불러오기"}
								</button>
							</div>
						)}
						{transcript && (
							<div className="table-wrap" style={{ maxHeight: 320, overflow: "auto" }}>
								<table className="table">
									<tbody>
										{transcript.map((u) => (
											// idx 는 조각 안에서만 0 부터라 조각을 넘으면 겹친다. 시작 초로 구분한다.
											<tr key={`${u.start_sec}-${u.idx}`}>
												<td style={{ width: 56 }} className="sm-meta">
													{time(u.start_sec)}
												</td>
												<td>{u.text}</td>
											</tr>
										))}
									</tbody>
								</table>
							</div>
						)}
					</details>

					<details className="sm-fold" {...guideAttr("log-cost")}>
						<summary>
							API 비용 (추정) —{" "}
							{data.cost.krw.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}원
						</summary>
						<CostDetail cost={data.cost} />
					</details>

					<details className="sm-fold" {...guideAttr("log-calls")}>
						<summary>단계 기록 {data.stageCalls.length}건</summary>
						<div className="table-wrap" style={{ maxHeight: 280, overflow: "auto" }}>
							<table className="table">
								<thead>
									<tr>
										<th>단계</th>
										<th>모델</th>
										<th>토큰</th>
										<th>소요</th>
										<th>본문</th>
									</tr>
								</thead>
								<tbody>
									{data.stageCalls.map((call) => (
										<StageCallRow key={call.id} call={call} />
									))}
								</tbody>
							</table>
						</div>
					</details>
				</>
			)}
		</>
	);
}

/**
 * 단계 기록 한 줄. **프롬프트와 원본 응답을 펼쳐 볼 수 있다.**
 *
 * 🔴 이게 있는 이유: 판정이 이상해 보일 때 "모델이 무엇을 보고 무엇을 답했는지" 를 확인할 방법이
 * 없었다. 같은 호출을 다시 하는 것뿐이었고, 무료 등급에서는 그 재현이 하루 할당량을 깎는다.
 *
 * 본문은 **누를 때 읽는다.** 목록에 미리 실으면 화면 한 번에 수 MB 가 오간다.
 */
function StageCallRow({ call }: { call: ShortsStageCall }) {
	const [body, setBody] = useState<ShortsStageCallBody | null>(null);
	const [busy, setBusy] = useState(false);
	const [failed, setFailed] = useState(false);

	const toggle = async () => {
		if (body) {
			setBody(null);
			return;
		}
		setBusy(true);
		setFailed(false);
		try {
			setBody(await fetchStageCallBody(call.id));
		} catch {
			setFailed(true);
		} finally {
			setBusy(false);
		}
	};

	return (
		<>
			<tr>
				<td>
					{STAGE_LABEL[call.stage] ?? call.stage}
					{call.error && <span className="tag tag--rejected">실패</span>}
				</td>
				<td className="sm-meta">{call.model ?? "-"}</td>
				<td className="sm-meta">
					{call.input_tokens === null
						? "-"
						: `in ${call.input_tokens} / out ${call.output_tokens} / think ${call.thinking_tokens ?? 0}`}
				</td>
				<td className="sm-meta">
					{call.latency_ms === null ? "-" : `${(call.latency_ms / 1000).toFixed(1)}s`}
				</td>
				<td>
					{/* 🔴 본문이 없는 기록도 많다 — LLM 이 아닌 단계(전사·렌더·청크)와, 이 컬럼이
					    생기기 전(2026-09-09)의 호출이다. 없는 것에 버튼을 두면 눌러도 빈 칸이 나온다. */}
					{call.has_body ? (
						<button type="button" className="button button--small" onClick={toggle} disabled={busy}>
							{busy ? "…" : body ? "닫기" : "보기"}
						</button>
					) : (
						<span className="sm-meta">-</span>
					)}
				</td>
			</tr>
			{failed && (
				<tr>
					<td colSpan={5} className="state state--error">
						본문을 읽지 못했습니다.
					</td>
				</tr>
			)}
			{body && (
				<tr>
					<td colSpan={5}>
						{/* 프롬프트가 먼저다 — "무엇을 보았나" 를 알고 나서야 응답이 읽힌다. */}
						<Pane title="프롬프트" text={body.prompt} />
						<Pane title="원본 응답" text={body.response} />
						{body.error && <Pane title="오류" text={body.error} />}
					</td>
				</tr>
			)}
		</>
	);
}

function Pane({ title, text }: { title: string; text: string | null }) {
	if (!text) {
		return null;
	}
	return (
		<details className="sm-fold" open>
			<summary>
				{title} <span className="sm-meta">{text.length.toLocaleString()}자</span>
			</summary>
			{/* 🔴 프롬프트는 줄바꿈과 들여쓰기가 뜻을 갖는다(구간 머리글·번호 붙은 대사 줄).
			    한 줄로 흘리면 어느 구간의 몇 번째 줄인지 읽을 수 없다. */}
			<pre className="sm-pre">{text}</pre>
		</details>
	);
}

// 🔴 추정이다. thinking 토큰은 출력 단가로 과금돼 비용이 여기서 튀므로 따로 보여준다.
function CostDetail({ cost }: { cost: ShortsCost }) {
	return (
		<>
			<div className="table-wrap">
				<table className="table">
					<tbody>
						<tr>
							<td>LLM 호출</td>
							<td>{cost.llmCalls}회</td>
						</tr>
						<tr>
							<td>입력 토큰</td>
							<td>{cost.inputTokens.toLocaleString()}</td>
						</tr>
						<tr>
							<td>출력 토큰</td>
							<td>{cost.outputTokens.toLocaleString()}</td>
						</tr>
						<tr>
							<td>사고(thinking) 토큰</td>
							<td>
								{cost.thinkingTokens.toLocaleString()}{" "}
								<span className="sm-meta">출력 단가로 과금됩니다</span>
							</td>
						</tr>
						<tr>
							<td>합계</td>
							<td>
								<strong>{cost.krw.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}원</strong>{" "}
								<span className="sm-meta">${cost.usd.toFixed(4)}</span>
							</td>
						</tr>
					</tbody>
				</table>
			</div>
			<p className="sm-meta">
				{cost.rate.model} · 입력 ${cost.rate.inputUsdPer1M}/1M · 출력 ${cost.rate.outputUsdPer1M}
				/1M · ₩{cost.rate.usdKrw}/$ 기준
			</p>
		</>
	);
}
