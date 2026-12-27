import { Dialog } from "@base-ui/react/dialog";
import type { ReactNode, RefObject } from "react";

// The frame of the dialogs (`ui-mocks/player-auth.html`, `player-play.html`, `.dialog`): modal, over
// the scrim, closed by its own buttons or Escape. `finalFocus` is where the focus goes on closing,
// where what opened the dialog is no longer there.
export function Modal({
  title,
  onClose,
  finalFocus,
  children,
}: {
  title: ReactNode;
  onClose: () => void;
  finalFocus?: RefObject<HTMLElement | null>;
  children: ReactNode;
}) {
  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-20 bg-scrim" />
        <Dialog.Popup
          finalFocus={finalFocus}
          className="fixed top-1/2 left-1/2 z-30 max-h-[90vh] w-[min(92vw,440px)] -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-[10px] border border-border bg-card shadow-lg"
        >
          <Dialog.Title className="border-b border-border px-5 py-3 font-mono text-[13px] font-semibold break-words">{title}</Dialog.Title>
          <div className="p-5">{children}</div>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

// The dialog's last row, to the body's edges: what closes it or sends it.
export function ModalFoot({ children }: { children: ReactNode }) {
  return <div className="-mx-5 mt-4 -mb-5 flex flex-wrap justify-end gap-2 border-t border-border px-5 py-3">{children}</div>;
}
