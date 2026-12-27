import { Wrench } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Panel } from "@/components/Panel";
import { usePageTitle } from "@/layout/usePageTitle";
import { useSession } from "@/session/useSession";

// The staff's named placeholder page (Concept §1: staff "reach their interface regardless";
// `ui-mocks/staff-placeholder.html`): a heading, the account's role, one sentence that staff work
// through the API until the admin interface arrives. It reads no aggregate, so it stands the same
// in every run state.
export function StaffPlaceholder() {
  const { t } = useTranslation("auth");
  const { view } = useSession();
  const role = view.status === "live" ? view.session.role : "";
  usePageTitle(t("staff.title"));
  return (
    <Panel id="staff-title" level={1} title={t("staff.title")} icon={<Wrench aria-hidden="true" />} className="mx-auto mt-10 w-full max-w-[560px]">
      <div className="grid justify-items-start gap-3 p-5">
        <p className="rounded border border-accent-dim px-2 py-[3px] font-mono text-[10.5px] tracking-wide text-accent-text uppercase">
          {role === "admin" ? t("staff.roleAdmin") : t("staff.roleGameadmin")}
        </p>
        <p className="text-muted-foreground">{t("staff.body")}</p>
      </div>
    </Panel>
  );
}
