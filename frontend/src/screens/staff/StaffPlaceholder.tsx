import { useTranslation } from "react-i18next";
import { useSession } from "@/session/useSession";

// The staff's named placeholder page (Concept §1: staff "reach their interface regardless";
// `ui-mocks/staff-placeholder.html`): a heading, the account's role, one sentence that staff work
// through the API until the admin interface arrives. It reads no aggregate, so it stands the same
// in every run state.
export function StaffPlaceholder() {
  const { t } = useTranslation("auth");
  const { view } = useSession();
  const role = view.status === "live" ? view.session.role : "";
  return (
    <section aria-labelledby="staff-title" className="mx-auto mt-16 max-w-lg rounded-lg border border-border bg-card p-6">
      <h1 id="staff-title" className="mb-2 text-lg font-bold">
        {t("staff.title")}
      </h1>
      <p className="mb-3 text-sm font-medium">{role === "admin" ? t("staff.roleAdmin") : t("staff.roleGameadmin")}</p>
      <p className="text-muted-foreground">{t("staff.body")}</p>
    </section>
  );
}
