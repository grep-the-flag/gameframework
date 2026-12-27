import { useEffect, useId, useState } from "react";
import { useTranslation } from "react-i18next";
import type { components } from "@/api/schema";
import { button } from "@/components/button";

export type Reward = components["schemas"]["TeamRewardOut"];

const CONFIRMED_MS = 2_000;

// Hands the clipboard exactly the served string, and confirms by its own label for a moment once
// the browser has taken it. A copy the browser refuses confirms nothing.
function Copy({ value, of }: { value: string; of: string }) {
  const { t } = useTranslation("play");
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), CONFIRMED_MS);
    return () => clearTimeout(timer);
  }, [copied]);

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <>
      <button type="button" aria-describedby={of} className={button({ kind: "ghost", size: "small" })} onClick={() => void copy()}>
        {copied ? t("loot.copied") : t("loot.copy")}
      </button>
      {/* The button's new words are not announced; this says them. */}
      <span role="status" className="sr-only">
        {copied ? t("loot.copied") : ""}
      </span>
    </>
  );
}

function Value({ text }: { text: string }) {
  return <pre className="mt-1.5 rounded-[7px] border border-border bg-background px-3 py-[9px] font-mono text-[12.5px] break-all whitespace-pre-wrap">{text}</pre>;
}

function Member({ name, value }: { name: string; value: string }) {
  const id = useId();
  return (
    <div className="mt-2.5">
      <dt id={id} className="font-mono text-xs break-all text-muted-foreground">
        {name}
      </dt>
      <dd>
        <Copy value={value} of={id} />
        <Value text={value} />
      </dd>
    </div>
  );
}

// One earned reward as served (api-surface.md §2.7; SDK contract §6): its name, its type, and its
// value, a text on one line or an object member by member, each with its own copy action. A value
// is text and nothing else: no markup and no link is made of it.
export function LootItem({ item }: { item: Reward }) {
  const { t } = useTranslation("play");
  const id = useId();
  const { value } = item;
  return (
    <li className="border-t border-border px-4 py-3.5 first:border-t-0">
      <div className="flex flex-wrap items-center gap-3">
        <h2 id={id} className="min-w-0 font-mono text-[13.5px] font-semibold break-all">
          {item.name}
        </h2>
        <span data-testid="loot-type" className="rounded border border-accent-dim px-2 py-0.5 font-mono text-[10.5px] tracking-wide text-accent-text uppercase">
          {t(`loot.type.${item.type}`)}
        </span>
        <span className="flex-1" />
        {typeof value === "string" && <Copy value={value} of={id} />}
      </div>
      {typeof value === "string" ? (
        <Value text={value} />
      ) : (
        <dl>
          {Object.entries(value).map(([name, text]) => (
            <Member key={name} name={name} value={text} />
          ))}
        </dl>
      )}
    </li>
  );
}
