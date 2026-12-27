import { useLayoutEffect, useRef } from "react";

// A control that is disabled while its request is out loses the focus with it. This gives it back
// with the answer: to the field the answer marked, else to the control, else, where the control is
// gone, to the box around it. A person who has moved on keeps their place.
export function useReturnedFocus<T extends HTMLElement>(busy: boolean) {
  const box = useRef<T>(null);
  const sent = useRef<Element | null>(null);
  const returned = useRef<Element | null>(null);

  // Called as the request is sent: remembers the control the person was at, where it is in the box.
  const sending = () => {
    sent.current = box.current?.contains(document.activeElement) ? document.activeElement : null;
  };

  useLayoutEffect(() => {
    const now = document.activeElement;
    const lost = now === null || now === document.body;
    const from = sent.current;
    if (from !== null) {
      if (busy) return;
      sent.current = null;
      if (!lost && now !== from) return;
      const marked = box.current?.querySelector<HTMLElement>('[aria-invalid="true"]');
      const back = marked ?? (from.isConnected ? (from as HTMLElement) : box.current);
      back?.focus();
      returned.current = back === from ? from : null;
    } else if (returned.current !== null) {
      // The read that follows an answer may take the control away after it got the focus back.
      if (!returned.current.isConnected) {
        returned.current = null;
        if (lost) box.current?.focus();
      } else if (returned.current !== now) returned.current = null;
    }
  });

  return { box, sending };
}
