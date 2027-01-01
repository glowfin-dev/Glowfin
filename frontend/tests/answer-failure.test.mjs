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

test("adds a retry error only to the saved answer it belongs to", () => {
  const failure = {
    messageId: 7,
    error: { type: "budget_exhausted", message: "Budget exhausted" },
  };
  const answer = fromStoredWithFailure(message(7), failure);

  assert.equal(answer.content, "The saved answer. [src/main.ts:1]");
  assert.equal(answer.error, failure.error);
});

test("does not apply a retry error after the saved answer was replaced", () => {
  const answer = fromStoredWithFailure(message(8), {
    messageId: 7,
    error: { type: "budget_exhausted", message: "Budget exhausted" },
  });

  assert.equal(answer.content, "The saved answer. [src/main.ts:1]");
  assert.equal(answer.error, null);
});

test("keeps an error already persisted on the saved answer", () => {
  const storedError = { type: "request_failed", message: "Saved backend error" };
  const answer = fromStoredWithFailure(message(7, { error: storedError }), {
    messageId: 7,
    error: { type: "budget_exhausted", message: "Unrelated frontend error" },
  });

  assert.deepEqual(answer.error, storedError);
});
