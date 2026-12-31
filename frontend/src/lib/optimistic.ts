/** Optimistic updates (28 Dec 2026): change the screen first, send the request in the background,
 * and undo the change with a message if the server does not confirm it.
 *
 * Only for low-stakes preferences and list edits. Anything involving money, brokers, billing,
 * security or owner controls waits for the server instead. */
export type Confirmation = { ok: true } | { ok: false; message: string };

export const UNCONFIRMED = "We couldn't confirm that change, so we've undone it. Check your connection and try again.";

export async function optimistic(steps: {
  apply: () => void;
  rollback: () => void;
  send: () => Promise<Confirmation>;
  onFailure: (message: string) => void;
  onSuccess?: () => void;
}): Promise<boolean> {
  steps.apply();
  let result: Confirmation;
  try {
    result = await steps.send();
  } catch {
    result = { ok: false, message: UNCONFIRMED };
  }
  if (result.ok) {
    steps.onSuccess?.();
    return true;
  }
  steps.rollback();
  steps.onFailure(result.message);
  return false;
}
