// The CSRF token the client holds, in memory and nowhere else (api-surface.md §2.2, ADR-0007).

// One successful fetch of a token. A request keeps the acquisition it sent, not only the string:
// two fetches within a second can return the same string, and a late refusal must tell the token
// it was sent with from one fetched after it (M4 Task 12, PLAN-019).
// It carries the user the token is bound to, null for a pre-session token (api-surface.md §2.2,
// M4 Task 13), which the session owner compares before the send, and the session owner's epoch its
// fetch was sent in (M4 Task 16), since a token from before a hold is not used.
export type Token = { readonly value: string; readonly userId: string | null; readonly sentIn: number };
export type Acquisition = Token;

export function createCsrf(fetchToken: () => Promise<Token>) {
  let held: Acquisition | null = null;
  let inFlight: Promise<Acquisition> | null = null;
  // Counts the resets: a fetch that began before one does not hold its token, since the session
  // it was fetched for may be the one that reset ended (Q33, point 5).
  let epoch = 0;

  // The held token, or the fetch in flight that callers share, or a new fetch. A failed fetch is
  // not kept: the next call fetches again, so the person is free to try again.
  function acquire(): Promise<Acquisition> {
    if (held !== null) return Promise.resolve(held);
    if (inFlight !== null) return inFlight;
    const began = epoch;
    const fetching = fetchToken().then((token) => {
      const acquisition: Acquisition = { ...token };
      if (epoch === began) held = acquisition;
      return acquisition;
    });
    inFlight = fetching;
    const settled = () => {
      if (inFlight === fetching) inFlight = null;
    };
    fetching.then(settled, settled);
    return fetching;
  }

  // A request was refused with this acquisition: drop it, unless a newer one is held by now.
  function release(acquisition: Acquisition): void {
    if (held === acquisition) held = null;
  }

  // The session changed (a login, a password change, a logout answered with success): nothing held
  // fits it, and a fetch in flight is not held when it lands.
  function reset(): void {
    held = null;
    inFlight = null;
    epoch += 1;
  }

  return { acquire, release, reset };
}
