import { useState } from "react";

type ErrorState = {
  error: Error | null;
  isPending: boolean;
  errorUpdateCount: number;
};

type LastError = { key: string; error: Error | null };

export function retainedQueryError(
  query: ErrorState,
  key: string,
  last: LastError,
): Error | null {
  return query.error ??
    (query.isPending && query.errorUpdateCount > 0 && last.key === key
      ? last.error
      : null);
}

/** With no cached data, React Query clears its error while a new fetch is pending.
 * Keep the last error for that query until it succeeds, resets, or changes key. */
export function useLastError(query: ErrorState, key: string): Error | null {
  const [last, setLast] = useState({ key, error: query.error });
  const error = retainedQueryError(query, key, last);

  if (last.key !== key || last.error !== error) setLast({ key, error });
  return error;
}
