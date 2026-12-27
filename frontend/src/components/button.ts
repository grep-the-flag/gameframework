import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

// The layout source's buttons (`ui-mocks/player.html`, `.btn`, `.btn.ghost`, `.btn.small`). A busy
// button is disabled natively; `useReturnedFocus` gives back the focus that costs it.
const variants = cva("inline-flex items-center justify-center gap-1.5 rounded-[7px] border text-[13px] font-semibold disabled:opacity-60 [&>svg]:size-3.5", {
  variants: {
    kind: {
      primary: "border-primary bg-primary text-primary-foreground",
      ghost: "border-border text-foreground hover:bg-muted",
    },
    size: {
      default: "min-h-9 px-3.5 py-2",
      small: "min-h-8 px-[11px] py-[5px] text-xs",
    },
  },
  defaultVariants: { kind: "primary", size: "default" },
});

export function button({ className, ...look }: VariantProps<typeof variants> & { className?: string } = {}) {
  return cn(variants(look), className);
}
