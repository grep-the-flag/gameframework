import { isParticipant } from "@/session/roles";
import { useSession } from "@/session/useSession";
import { Interim } from "./Interim";
import { PlayerPage } from "./PlayerPage";

// `/` mounts the player page for a live, unrestricted participant alone (PLAN-T16-001, 010). Until
// Task 15 gives the other sessions their own routes, the routing falls back to `/` for a signed-out,
// a restricted and a staff session: they see the neutral view, which reads nothing. The page is keyed
// by the session's user, so a change of account drops its state, its answers in flight, its pending
// start keys and the top bar's data (PLAN-T16-003).
export function Participant() {
  const { view } = useSession();
  if (view.status === "live" && isParticipant(view.session.role) && !view.session.must_change_password) {
    return <PlayerPage key={view.session.user_id} />;
  }
  return <Interim />;
}
