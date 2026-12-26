// Run with Node 22: node --experimental-transform-types --test tests/unit/web-retry.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, isNotFound, retryInterval } from "../../frontend/src/lib/api.ts";

test("only a 404 means the repository or brief is missing", () => {
  for (const status of [401, 403, 404]) {
    const error = new ApiError(status, "Request failed");
    assert.equal(isNotFound(error), status === 404);
    assert.equal(retryInterval(error), false);
  }
});

test("a lost connection or server error triggers slow polling until recovery", () => {
  const offline = new TypeError("Failed to fetch");
  const unavailable = new ApiError(503, "Unavailable");
  for (const error of [offline, unavailable]) {
    assert.equal(isNotFound(error), false);
    assert.equal(retryInterval(error), 5000);
  }
  assert.equal(retryInterval(null), false);
});
