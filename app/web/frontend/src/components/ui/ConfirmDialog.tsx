import { useEffect, useRef, type ReactNode } from "react";
import { CircleCheck, Info, OctagonAlert, TriangleAlert, X } from "lucide-react";

export type ConfirmTone = "info" | "warning" | "danger" | "success";

export interface ConfirmAction {
  label: string;
  variant?: "primary" | "secondary" | "ghost" | "danger";
  onClick: () => void;
}

export interface ConfirmContent {
  tone: ConfirmTone;
  title: string;
  lead?: string;
  body?: ReactNode;
  actions: ConfirmAction[];
}

const ICONS = { info: Info, warning: TriangleAlert, danger: OctagonAlert, success: CircleCheck };

// A modal pop-up for warnings and confirmations. Every action closes it before running.
export function ConfirmDialog({ content, onClose }: { content: ConfirmContent | null; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (content && !dialog.current?.open) dialog.current?.showModal();
    if (!content && dialog.current?.open) dialog.current.close();
  }, [content]);
  const Icon = content ? ICONS[content.tone] : Info;
  return (
    <dialog ref={dialog} className="confirm-dialog" aria-labelledby="confirm-dialog-title" onCancel={onClose} onClose={onClose}
      onClick={event => { if (event.target === dialog.current) onClose(); }}>
      {content && <div className="confirm-dialog__inner">
        <div className="confirm-dialog__head">
          <span className={`confirm-dialog__icon confirm-dialog__icon--${content.tone}`}><Icon size={22} /></span>
          <div><h2 id="confirm-dialog-title">{content.title}</h2>{content.lead && <p>{content.lead}</p>}</div>
          <button type="button" className="confirm-dialog__close" aria-label="Close" onClick={onClose}><X size={18} /></button>
        </div>
        {content.body && <div className="confirm-dialog__body">{content.body}</div>}
        <div className="confirm-dialog__actions">
          {content.actions.map(action => (
            <button key={action.label} type="button" className={`btn btn--${action.variant ?? "secondary"} btn--sm`}
              onClick={() => { onClose(); action.onClick(); }}>{action.label}</button>
          ))}
        </div>
      </div>}
    </dialog>
  );
}
