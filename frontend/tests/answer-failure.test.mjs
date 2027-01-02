import assert from "node:assert/strict";
import test from "node:test";

import { fromStoredWithFailure } from "../src/lib/answer.ts";

const message = (id, meta = {}) => ({
  id,
  conversation_id: "conversation-1",
  role: "assistant",
  content: "The saved answer. [src/main.ts:1]",
  meta,
  created_at: "2027-01-01T00:00:00Z",
});

test("adds a retry error and deep flag only to the saved answer it belongs to", () => {
  const failure = {
    messageId: 7,
    error: { type: "budget_exhausted", message: "Budget exhausted" },
    deep: true,
  };
  const answer = fromStoredWithFailure(message(7), failure);

  assert.equal(answer.content, "The saved answer. [src/main.ts:1]");
  assert.equal(answer.error, null);
  assert.deepEqual(answer.failedRetry, { error: failure.error, deep: true });
});

test("does not apply a retry error after the saved answer was replaced", () => {
  const answer = fromStoredWithFailure(message(8), {
    messageId: 7,
    error: { type: "budget_exhausted", message: "Budget exhausted" },
    deep: false,
  });

  assert.equal(answer.content, "The saved answer. [src/main.ts:1]");
  assert.equal(answer.error, null);
  assert.equal(answer.failedRetry, undefined);
});

test("attaches a retry error without replacing an error persisted on the saved answer", () => {
  const storedError = { type: "request_failed", message: "Saved backend error" };
  const retryError = { type: "budget_exhausted", message: "Retry budget exhausted" };
  const answer = fromStoredWithFailure(message(7, { error: storedError }), {
    messageId: 7,
    error: retryError,
    deep: false,
  });

  assert.deepEqual(answer.error, storedError);
  assert.deepEqual(answer.failedRetry, { error: retryError, deep: false });
});
