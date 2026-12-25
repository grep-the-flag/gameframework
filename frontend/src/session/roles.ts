// The one rule for who a session's role makes (api-surface.md §2.2): staff are `admin` and
// `gameadmin`, participants `captain` and `player`, and a role that is none of the four is not
// understood. The session owner and the routes both read it from here.
const STAFF: ReadonlySet<string> = new Set(["admin", "gameadmin"]);
const PARTICIPANTS: ReadonlySet<string> = new Set(["captain", "player"]);

export const isStaff = (role: string): boolean => STAFF.has(role);
export const isParticipant = (role: string): boolean => PARTICIPANTS.has(role);
export const isKnownRole = (role: string): boolean => isStaff(role) || isParticipant(role);
