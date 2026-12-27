import type { ReactNode, Ref } from "react";
import { cn } from "@/lib/utils";

// A panel of the layout source (`ui-mocks/player.html`, `.panel`, `.panel-h`): the header bar with
// its icon, its heading and what acts on the whole panel, then the body. The heading names the
// region; `id` is the heading's. A panel given a `ref` can be handed the focus.
export function Panel({
  id,
  title,
  level = 2,
  icon,
  actions,
  className,
  ref,
  children,
}: {
  id: string;
  title: ReactNode;
  level?: 1 | 2;
  icon?: ReactNode;
  actions?: ReactNode;
  className?: string;
  ref?: Ref<HTMLElement>;
  children: ReactNode;
}) {
  const Heading = level === 1 ? "h1" : "h2";
  return (
    <section ref={ref} tabIndex={ref === undefined ? undefined : -1} aria-labelledby={id} className={cn("min-w-0 rounded-[10px] border border-border bg-card", className)}>
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3 [&>svg]:size-3.5 [&>svg]:text-accent-text">
        {icon}
        <Heading id={id} className="min-w-0 flex-1 font-mono text-[11.5px] font-medium tracking-[.12em] break-words text-muted-foreground uppercase">
          {title}
        </Heading>
        {actions}
      </div>
      {children}
    </section>
  );
}
