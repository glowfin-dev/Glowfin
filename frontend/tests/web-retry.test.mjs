// Run with npm test from frontend/ (Node 22+).
import assert from "node:assert/strict";
import test from "node:test";
import { retainedQueryError } from "../src/hooks/useLastError.ts";
import { ApiError, connectionErrorMessage, isNotFound, retryInterval } from "../src/lib/api.ts";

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


test("show server response errors, not transport errors", () => {
  assert.equal(connectionErrorMessage(new ApiError(401, "Token required")), "Token required");
  assert.equal(connectionErrorMessage(new ApiError(503, "Server restarting")), "Server restarting");
  assert.equal(connectionErrorMessage(new TypeError("Failed to fetch")), "Can't reach the server.");
});


test("keep a no-data query's error through successive retries", () => {
  const offline = new TypeError("Failed to fetch");
  const later = new ApiError(503, "Restarting");
  const pending = (errorUpdateCount) => ({ error: null, isPending: true, errorUpdateCount });
  const failed = (error, errorUpdateCount) => ({ error, isPending: false, errorUpdateCount });
  let last = { key: "repo-a", error: null };
  const render = (query, key = "repo-a") => {
    const error = retainedQueryError(query, key, last);
    last = { key, error };
    return error;
  };
  assert.equal(render(pending(0)), null);
  assert.equal(render(failed(offline, 1)), offline);
  assert.equal(render(pending(1)), offline);
  assert.equal(render(failed(later, 2)), later);
  assert.equal(render(pending(2)), later);
  assert.equal(render({ error: null, isPending: false, errorUpdateCount: 2 }), null);
  assert.equal(render(pending(2)), null);
  assert.equal(render(failed(offline, 3)), offline);
  assert.equal(render(pending(0)), null); // query reset
  assert.equal(render(failed(offline, 1)), offline);
  assert.equal(render(pending(1), "repo-b"), null); // different key, even with old failures
  assert.equal(render(failed(later, 2), "repo-b"), later);
});
