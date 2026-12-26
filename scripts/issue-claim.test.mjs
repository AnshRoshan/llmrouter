// Exercise the actual trusted inline workflow handler against synthetic APIs.
// No token, provider, external requests, or repository mutation.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { Script } from "node:vm";

const yaml = readFileSync(new URL("../.github/workflows/issue-claim.yml", import.meta.url), "utf8");
// The workflow intentionally has one literal github-script block and no
// checkout. Extract that literal, not a second reimplementation of its logic.
const lines = yaml.split("\n");
const marker = lines.indexOf("          script: |");
assert.ok(marker >= 0);
assert.equal(lines.lastIndexOf("          script: |"), marker);
const scriptLines = [];
for (const line of lines.slice(marker + 1)) {
  if (line && !line.startsWith("            ")) break;
  scriptLines.push(line.slice(12));
}
const handler = new Script(`(async () => {\n${scriptLines.join("\n")}\n})()`);

const author = { login: "community-user", id: 44, type: "User" };
const other = { login: "other-user", id: 45, type: "User" };
const repo = { owner: "example-owner", repo: "example-repo" };
const issue = {
  id: 456, number: 12, state: "open", locked: false, assignee: null,
  assignees: [], labels: [{ name: "help wanted" }, { name: "priority: community" }],
  url: "https://api.github.com/repos/example-owner/example-repo/issues/12",
};
const comment = { id: 789, body: "/assign me", user: author, issue_url: issue.url };
const eligibleAfter = { ...issue, assignee: author, assignees: [author] };
const apiError = status => Object.assign(new Error("synthetic"), { status });

async function run(options = {}) {
  const calls = [];
  const messages = [];
  let reads = 0;
  function call(name, params) {
    calls.push([name, JSON.parse(JSON.stringify(params))]);
  }
  const core = {
    info: text => messages.push(["info", text]),
    warning: text => messages.push(["warning", text]),
    setFailed: text => messages.push(["failed", text]),
  };
  const context = {
    eventName: options.eventName ?? "issue_comment", repo,
    payload: {
      action: options.action ?? "created",
      issue: options.eventIssue ?? issue,
      comment: options.eventComment ?? comment,
      sender: options.sender ?? author,
    },
  };
  const github = {
    rest: { issues: {
      async getComment(params) {
        call("comment", params);
        if (options.commentError) throw options.commentError;
        return { data: options.liveComment ?? comment };
      },
      async get(params) {
        call("issue", params);
        if (++reads === 1) {
          if (options.issueError) throw options.issueError;
          return { data: options.fresh ?? issue };
        }
        if (options.verifyError) throw options.verifyError;
        return { data: options.after ?? eligibleAfter };
      },
      async addAssignees(params) {
        call("add", params);
        if (options.addError) throw options.addError;
        return { status: 201 };
      },
    }},
    async request(route, params) {
      assert.equal(route, "GET /repos/{owner}/{repo}/issues/{issue_number}/assignees/{assignee}");
      call("permission", params);
      if (options.permissionError) throw options.permissionError;
      return { status: options.permissionStatus ?? 204 };
    },
  };
  await handler.runInNewContext({ context, github, core });
  return { calls, messages, names: calls.map(([name]) => name) };
}

test("exact eligible self-claim checks the live author and issue then adds only that user", async () => {
  const result = await run();
  assert.deepEqual(result.names, ["comment", "permission", "issue", "add", "issue"]);
  assert.deepEqual(result.calls[0][1], { ...repo, comment_id: 789 });
  assert.deepEqual(result.calls[1][1], { ...repo, issue_number: 12, assignee: author.login });
  assert.deepEqual(result.calls[3][1], { ...repo, issue_number: 12, assignees: [author.login] });
  assert.deepEqual(result.messages, [["info", "Assignment confirmed for the exact self-claim commenter."]]);
});

test("only the exact standalone command on a newly-created human issue comment can start a claim", async () => {
  const variants = [
    { action: "edited" }, { eventName: "pull_request_target" },
    ...["/ASSIGN ME", "/assign other", "please /assign me", "/assign me\nextra",
      "/assign me ", "\u0024{{ secrets.EXAMPLE }}", "/assign me; false"].map(body =>
      ({ eventComment: { ...comment, body } })),
    { eventIssue: { ...issue, pull_request: {} } },
    { eventIssue: { ...issue, state: "closed" } },
    { eventIssue: { ...issue, locked: true } },
    { eventIssue: { ...issue, number: "../other" } },
    { eventComment: { ...comment, user: { ...author, type: "Bot" } } },
    { sender: { ...author, type: "Bot" } },
    { sender: other },
    { eventComment: { ...comment, user: { ...author, login: "a/b" } } },
  ];
  for (const options of variants) {
    assert.deepEqual((await run(options)).names, [], JSON.stringify(options));
  }
});

test("no claim is ever attempted for assigned, noncommunity, security, maintainer, roadmap or design work", async () => {
  const blocked = ["priority: critical", "priority: maintainer", "status: maintainer-owned",
    "roadmap", "Roadmap", "difficulty: advanced", "status: needs design", "security", "area: security"];
  const ineligible = [
    ...blocked.map(name => ({ ...issue, labels: [...issue.labels, { name }] })),
    { ...issue, labels: [{ name: "help wanted" }] },
    { ...issue, labels: [{ name: "priority: community" }] },
    { ...issue, assignee: other, assignees: [other] },
  ];
  for (const candidate of ineligible) {
    assert.deepEqual((await run({ eventIssue: candidate })).names, []);
    const refreshed = await run({ fresh: candidate });
    assert.deepEqual(refreshed.names, ["comment", "permission", "issue"]);
  }
});

test("changed/deleted comment, unavailable assignee, and stale issue are safe no-ops", async () => {
  for (const options of [
    { liveComment: { ...comment, body: "I withdraw" } },
    { liveComment: { ...comment, user: other } },
    { commentError: apiError(404) },
  ]) assert.deepEqual((await run(options)).names, ["comment"]);
  for (const options of [
    { permissionError: apiError(404) }, { permissionError: apiError(403) },
    { permissionStatus: 200 },
  ]) assert.deepEqual((await run(options)).names, ["comment", "permission"]);
  for (const options of [
    { fresh: { ...issue, state: "closed" } }, { fresh: { ...issue, locked: true } },
    { fresh: { ...issue, id: 999 } }, { fresh: { ...issue, pull_request: {} } },
    { liveComment: { ...comment, issue_url: "https://api.github.com/other" } },
  ]) assert.deepEqual((await run(options)).names, ["comment", "permission", "issue"]);
});

test("GitHub may ignore unavailable assignees; an unconfirmed assignment is not success", async () => {
  const result = await run({ after: issue });
  assert.deepEqual(result.names, ["comment", "permission", "issue", "add", "issue"]);
  assert.equal(result.messages.at(-1)[0], "warning");
  assert.match(result.messages.at(-1)[1], /No assignment confirmed/);
});

test("manual assignment races or an ambiguous write never cause removal or retry", async () => {
  for (const options of [
    { after: { ...eligibleAfter, assignees: [author, other] } },
    { after: { ...eligibleAfter, labels: [...issue.labels, { name: "roadmap" }] } },
    { addError: apiError(500) },
    { addError: apiError(422), after: issue },
    { verifyError: apiError(503) },
  ]) {
    const result = await run(options);
    assert.deepEqual(result.names, ["comment", "permission", "issue", "add", "issue"]);
    assert.ok(["warning", "failed"].includes(result.messages.at(-1)[0]));
  }
});

test("API read failures never attempt a write", async () => {
  for (const options of [
    { commentError: apiError(500) },
    { permissionError: apiError(500) },
    { issueError: apiError(500) },
  ]) {
    const result = await run(options);
    assert.ok(!result.names.includes("add"));
    assert.equal(result.messages.at(-1)[0], "failed");
  }
});
