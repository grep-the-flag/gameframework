import { Users } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { PlayerDashboard } from "@/api/endpoints";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { AuthoredText } from "@/content/AuthoredText";
import type { Issued, Renamed } from "@/play/usePlayerDashboard";
import { useSession } from "@/session/useSession";
import { OtpDialog } from "./OtpDialog";
import { RenameTeamDialog } from "./RenameTeamDialog";

type Team = NonNullable<PlayerDashboard["team"]>;
type Member = Team["roster"][number];
export type TeamActions = {
  held: boolean;
  renaming: boolean;
  issuing: ReadonlySet<string>;
  rename: (teamId: string, name: string) => Promise<Renamed | null>;
  issue: (memberId: string) => Promise<Issued | null>;
};
type Open = { kind: "rename" } | { kind: "code"; memberId: string };
// A member's marks: captain, and whether they have activated.
const TAG = "rounded border px-1.5 py-0.5 font-mono text-[10.5px] tracking-wide uppercase";

// An erased member has neither name; one who never set a display name goes by the username.
const nameOf = (member: Member) => member.display_name ?? member.username;
// A code is for a member who has neither activated nor captains, and an erased member's row offers
// nothing (RULING-007).
const takesACode = (member: Member) => member.username !== null && !member.activated && !member.is_captain;

// The rail's team block (`ui-mocks/player-play.html`, `team.panel-*`; M4 Task 18): the roster as
// served, and the captain's two actions. The page keys it by the team, so what is open for one
// team does not carry to another.
export function TeamPanel({ team, actions }: { team: Team; actions: TeamActions }) {
  const { t } = useTranslation("team");
  const { view } = useSession();
  const session = view.status === "live" ? view.session : null;
  // The session and the served team are two reads: the actions stand where both say the person
  // captains this team (PLAN-T18-013).
  const captain =
    session !== null &&
    session.is_captain &&
    session.team_id === team.id &&
    team.roster.some((member) => member.user_id === session.user_id && member.is_captain);
  const [open, setOpen] = useState<Open | null>(null);
  // The member last asked a code for: its button is disabled while that request is out, so the
  // focus returns to it once the dialog is closed and the answer is in, whichever is later.
  const [asked, setAsked] = useState("");
  const { box, sending } = useReturnedFocus<HTMLElement>(open !== null || actions.issuing.has(asked));
  const coded = open?.kind === "code" ? team.roster.find((member) => member.user_id === open.memberId) : undefined;
  // What a dialog is about can be gone: it closes, and does not come back when that returns.
  const gone = open !== null && (!captain || (open.kind === "code" && (coded === undefined || coded.username === null)));
  if (gone) setOpen(null);
  // A dialog closes itself alone: an answer that reaches one already closed closes no other.
  const close = () => setOpen((was) => (was === open ? null : was));

  return (
    <Panel ref={box} id="team-heading"title={t("panel.title")} icon={<Users aria-hidden="true" />}>
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <b className="min-w-0 font-mono text-[13.5px] font-semibold break-words">
          <AuthoredText text={team.name} />
        </b>
        {captain && (
          <button type="button" disabled={actions.held} className={button({ kind: "ghost", size: "small", className: "ml-auto" })} onClick={() => setOpen({ kind: "rename" })}>
            {t("panel.rename")}
          </button>
        )}
      </div>
      <ul>
        {team.roster.map((member) => {
          const name = nameOf(member);
          const busy = actions.issuing.has(member.user_id);
          return (
            <li key={member.user_id} className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5 text-[13px] last:border-b-0">
              <span className={name === null ? "italic text-muted-foreground" : "min-w-0 font-semibold break-words"}>
                {name === null ? t("panel.deletedUser") : <AuthoredText text={name} />}
              </span>
              {member.display_name !== null && member.username !== null && (
                <span className="min-w-0 break-all font-mono text-xs text-muted-foreground">
                  <AuthoredText text={member.username} />
                </span>
              )}
              {member.is_captain && <span className={`${TAG} border-accent-dim text-accent-text`}>{t("panel.captain")}</span>}
              <span className={`${TAG} ml-auto ${member.activated ? "border-ok-border text-ok" : "border-border text-muted-foreground"}`}>
                {t(member.activated ? "panel.activated" : "panel.notActivated")}
              </span>
              {captain && takesACode(member) && (
                <button
                  type="button"
                  disabled={busy || actions.held}
                  aria-busy={busy}
                  className={button({ kind: "ghost", size: "small" })}
                  onClick={() => {
                    sending();
                    setAsked(member.user_id);
                    setOpen({ kind: "code", memberId: member.user_id });
                  }}
                >
                  {busy ? t("panel.issuing") : t("panel.issue")}
                </button>
              )}
            </li>
          );
        })}
      </ul>
      {!gone && open?.kind === "rename" && (
        <RenameTeamDialog name={team.name} busy={actions.renaming} held={actions.held} onRename={(name) => actions.rename(team.id, name)} onClose={close} />
      )}
      {!gone && open?.kind === "code" && coded !== undefined && (
        <OtpDialog
          key={coded.user_id}
          member={nameOf(coded) ?? ""}
          eligible={takesACode(coded)}
          busy={actions.issuing.has(coded.user_id)}
          held={actions.held}
          onIssue={() => actions.issue(coded.user_id)}
          onClose={close}
        />
      )}
    </Panel>
  );
}
