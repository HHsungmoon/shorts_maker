import { useEffect, useRef } from "react";
import type { ReactNode } from "react";

interface ModalProps {
	open: boolean;
	title: string;
	onClose: () => void;
	children: ReactNode;
	/** 모양을 바꿔야 하는 모달용(세로 영상 등). 기본 폭·여백을 덮어쓴다. */
	variant?: string;
	/** 제목 바로 아래 한 줄. 본문을 주인공에게 통째로 내주고 싶을 때 쓴다. */
	subhead?: ReactNode;
}

/**
 * 네이티브 <dialog> 를 쓴다 — ESC 닫기, 포커스 트랩, 배경 비활성화가 기본으로 따라온다.
 *
 * `shared/` 에 있는 이유: 시청자 트리와 스튜디오 트리가 둘 다 썼다(시청자 트리는 2026-11-30 에 걷어냈다).
 * 지금 쓰는 곳은 스튜디오뿐이지만 옮기지 않는다 — 옮길 이유가 생기지 않았다.
 */
export function Modal({ open, title, onClose, children, variant, subhead }: ModalProps) {
	const ref = useRef<HTMLDialogElement>(null);

	useEffect(() => {
		const dialog = ref.current;
		if (!dialog) {
			return;
		}
		if (open && !dialog.open) {
			dialog.showModal();
		} else if (!open && dialog.open) {
			dialog.close();
		}
	}, [open]);

	return (
		<dialog
			ref={ref}
			className={`modal${variant ? ` ${variant}` : ""}`}
			onClose={onClose}
			onClick={(event) => {
				// 바깥(backdrop)을 눌렀을 때만 닫는다. 내용 클릭은 dialog 자신이 target 이 아니다.
				if (event.target === ref.current) {
					onClose();
				}
			}}
		>
			<div className="modal__head">
				<div className="modal__headrow">
					<h2 className="modal__title">{title}</h2>
					<button type="button" className="modal__close" onClick={onClose} aria-label="닫기">
						×
					</button>
				</div>
				{/* 제목에 딸린 한 줄(수요·바로가기 등). 본문이 아니라 머리에 두면 본문 전체를
				    주인공에게 줄 수 있다 — 숏폼 모달이 그래서 이걸 쓴다. */}
				{subhead && <div className="modal__subhead">{subhead}</div>}
			</div>
			<div className="modal__body">{children}</div>
		</dialog>
	);
}
