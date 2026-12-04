import { test } from "node:test";
import { strict as assert } from "node:assert";

test("planTarget plans form-free off-board statuses via REST POST without board data and keeps uncertain-write recovery", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const { planTransitionRoute } =
    await import("../../scripts/jira_protocol/route.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-offboard-"));
  let status = "10206",
    catalogTrashedId = "10203",
    liveTrashedId = "10203",
    trashTransitionId = 61,
    duplicateTarget = "10203",
    hasForm = false,
    directTrashed = true,
    duplicateTrashed = false,
    losePost = false,
    omitReadbackStatus = false,
    puts = 0,
    boardReads = 0;
  const posts = [];
  const transport = {
    async request(req) {
      if (req.method === "PUT") {
        puts += 1;
        return { payload: {} };
      }
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-1/transitions"
      ) {
        posts.push(req);
        status = omitReadbackStatus
          ? undefined
          : directTrashed
            ? "10203"
            : "10217";
        if (losePost) {
          losePost = false;
          throw new Error("response lost after dispatch");
        }
        return { payload: null, response: { status: 204 } };
      }
      if (req.path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 1 } };
      if (req.path.endsWith("transitions.json"))
        return {
          payload: {
            transitions: directTrashed
              ? [
                  {
                    id: trashTransitionId,
                    name: "Trashed",
                    targetStatus: liveTrashedId,
                    hasTransitionView: hasForm,
                  },
                  ...(duplicateTrashed
                    ? [
                        {
                          id: 62,
                          name: "Archive and trash",
                          targetStatus: duplicateTarget,
                          hasTransitionView: false,
                        },
                      ]
                    : []),
                ]
              : [
                  {
                    id: 41,
                    name: "In Progress",
                    targetStatus: "10217",
                    hasTransitionView: false,
                  },
                ],
          },
        };
      if (req.path.endsWith("allData.json")) {
        boardReads += 1;
        throw new Error("status routes must not read board data");
      }
      if (req.path === "/rest/api/2/status")
        return {
          payload: [
            { id: "10206", name: "To Do" },
            { id: "10217", name: "In Progress" },
            { id: catalogTrashedId, name: "Trashed" },
            { id: "10999", name: "Archived" },
          ],
        };
      assert.equal(req.path, "/rest/api/2/issue/LEL-1");
      return {
        payload: {
          key: "LEL-1",
          fields: {
            status: {
              id: status,
              name: status === "10203" ? "Trashed" : "To Do",
            },
          },
        },
      };
    },
  };
  try {
    const store = operationStore(dir);
    const idPlan = await store.planTarget("trash-id", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    assert.equal(idPlan.state, "AwaitingConfirmation");
    assert.equal(idPlan.routeResolution, "direct");
    assert.equal(idPlan.firstStep.transitionId, 61);
    assert.equal(idPlan.firstStep.targetColumn, null);
    assert.equal(posts.length, 0);

    const results = await Promise.all([
      store.confirm("trash-id", idPlan.confirmation, transport),
      operationStore(dir).confirm("trash-id", idPlan.confirmation, transport),
    ]);
    assert.ok(results.some((r) => r.state === "Completed"));
    assert.equal((await store.status("trash-id")).readback.statusId, "10203");
    assert.equal(
      (await store.confirm("trash-id", idPlan.confirmation, transport)).state,
      "Completed"
    );
    assert.equal(posts.length, 1);
    assert.equal(puts, 0);
    assert.deepEqual(posts[0].json, { transition: { id: "61" } });
    assert.equal(posts[0].expect, "text");
    assert.equal(posts[0].mutation, true);

    status = "10206";
    const namePlan = await store.planTarget("trash-name", transport, {
      issueKey: "LEL-1",
      status: "  trashed ",
    });
    assert.equal(namePlan.target.statusId, "10203");
    duplicateTrashed = true;
    duplicateTarget = ["10203"];
    assert.equal(
      (await store.confirm("trash-name", namePlan.confirmation, transport))
        .readback.statusId,
      "10203"
    );
    duplicateTrashed = false;
    duplicateTarget = "10203";
    assert.equal(posts.length, 2);

    status = "10206";
    // With the direct Trashed transition present the off-board target plans
    // without any board lookup.
    const directAgain = await planTransitionRoute(transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    assert.equal(directAgain.firstStep.targetColumn, null);
    await assert.rejects(
      store.planTarget("off-id", transport, {
        issueKey: "LEL-1",
        status: "10999",
      }),
      /No direct transition to target.*--via/
    );
    await assert.rejects(
      store.planTarget("off-name", transport, {
        issueKey: "LEL-1",
        status: "Archived",
      }),
      /No direct transition to target/
    );
    const viaOffBoard = await store.planTarget("via-off", transport, {
      issueKey: "LEL-1",
      via: "10203",
      status: "10217",
    });
    assert.equal(viaOffBoard.state, "AwaitingConfirmation");
    assert.equal(viaOffBoard.firstStep.targetColumn, null);

    hasForm = true;
    await assert.rejects(
      store.planTarget("formed", transport, {
        issueKey: "LEL-1",
        status: "10203",
      }),
      /workflow form/
    );
    hasForm = false;
    directTrashed = false;
    await assert.rejects(
      store.planTarget("non-direct", transport, {
        issueKey: "LEL-1",
        status: "10203",
      }),
      /No direct transition to target/
    );

    directTrashed = true;
    const revalPlan = await store.planTarget("trash-reval", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    directTrashed = false;
    assert.equal(
      (await store.confirm("trash-reval", revalPlan.confirmation, transport))
        .state,
      "Stale"
    );
    assert.equal(posts.length, 2);

    directTrashed = true;
    for (const [id, liveStatus, edgeTarget, edgeId = 61] of [
      ["malformed-source", ["10206"], "10203"],
      ["missing-edge-id", "10206", undefined],
      ["malformed-edge-id", "10206", "10203", [61]],
    ]) {
      status = "10206";
      liveTrashedId = "10203";
      trashTransitionId = 61;
      const livePlan = await store.planTarget(id, transport, {
        issueKey: "LEL-1",
        status: "10203",
      });
      status = liveStatus;
      liveTrashedId = edgeTarget;
      trashTransitionId = edgeId;
      const refused = await store.confirm(id, livePlan.confirmation, transport);
      assert.equal(refused.state, "Stale", id);
      assert.equal(refused.preDispatch, true, id);
      assert.equal(posts.length, 2, id);
    }
    status = "10206";
    liveTrashedId = "10203";
    trashTransitionId = 61;
    for (const [id, liveId] of [
      ["trash-ambiguous", 61],
      ["trash-replaced-by-two-choices", 63],
    ]) {
      const ambiguousPlan = await store.planTarget(id, transport, {
        issueKey: "LEL-1",
        status: "10203",
      });
      duplicateTrashed = true;
      trashTransitionId = liveId;
      const ambiguous = await store.confirm(
        id,
        ambiguousPlan.confirmation,
        transport
      );
      assert.equal(ambiguous.state, "Stale", id);
      assert.equal(ambiguous.preDispatch, true, id);
      assert.ok(
        ambiguous.message.includes(
          `${liveId} (Trashed), 62 (Archive and trash)`
        ),
        id
      );
      assert.match(
        ambiguous.message,
        /only when the status maps to a board column/,
        id
      );
      assert.equal(posts.length, 2, id);
      duplicateTrashed = false;
      trashTransitionId = 61;
    }

    const lostPlan = await store.planTarget("trash-lost", transport, {
      issueKey: "LEL-1",
      status: "10203",
    });
    losePost = true;
    assert.equal(
      (await store.confirm("trash-lost", lostPlan.confirmation, transport))
        .state,
      "Unknown"
    );
    status = ["10203"];
    const malformedReadback = await store.resume("trash-lost", () => transport);
    assert.equal(malformedReadback.state, "Unknown");
    assert.equal(malformedReadback.observation, undefined);
    status = "10203";
    const resumed = await store.resume("trash-lost", () => transport);
    assert.equal(resumed.state, "Unknown");
    assert.equal(resumed.observation.statusId, "10203");
    assert.equal(resumed.observation.targetObserved, true);
    assert.equal(posts.length, 3);
    assert.equal(puts, 0);
    assert.equal(boardReads, 0);

    status = "10206";
    catalogTrashedId = undefined;
    liveTrashedId = undefined;
    await assert.rejects(
      store.planTarget("missing-catalog-id", transport, {
        issueKey: "LEL-1",
        status: "Trashed",
      }),
      /status catalog entry.*positive status id/
    );
    catalogTrashedId = "10203";
    await assert.rejects(
      store.planTarget("missing-edge-target", transport, {
        issueKey: "LEL-1",
        status: "10203",
      }),
      /no transition is currently available/
    );
    liveTrashedId = "10203";
    const missingReadback = await store.planTarget(
      "missing-readback-id",
      transport,
      { issueKey: "LEL-1", status: "10203" }
    );
    omitReadbackStatus = true;
    assert.equal(
      (
        await store.confirm(
          "missing-readback-id",
          missingReadback.confirmation,
          transport
        )
      ).state,
      "Unknown"
    );
    assert.equal(posts.length, 4);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("ordered route crosses an off-board intermediate and stops after a verified first step when the next transition is missing", async () => {
  const { mkdtemp, rm } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-incident-"));
  let status = "10532";
  let hasSecond = true;
  const writes = [];
  const transport = {
    async request(req) {
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-1/transitions"
      ) {
        writes.push(req.json);
        status = String(req.json.transition.id) === "861" ? "10204" : "10218";
        return { payload: null, response: { status: 204 } };
      }
      if (req.path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 1 } };
      if (req.path.endsWith("transitions.json")) {
        if (status === "10532")
          return {
            payload: {
              transitions: [
                {
                  id: 861,
                  name: "Testing",
                  targetStatus: "10204",
                  hasTransitionView: false,
                },
              ],
            },
          };
        if (status === "10204" && hasSecond)
          return {
            payload: {
              transitions: [
                {
                  id: 862,
                  name: "Ready",
                  targetStatus: "10218",
                  hasTransitionView: false,
                },
              ],
            },
          };
        return { payload: { transitions: [] } };
      }
      if (req.path.endsWith("allData.json"))
        throw new Error("status routes must not read board data");
      assert.equal(req.path, "/rest/api/2/issue/LEL-1");
      return {
        payload: {
          key: "LEL-1",
          fields: {
            status: {
              id: status,
              name:
                status === "10532"
                  ? "Code Review"
                  : status === "10204"
                    ? "Testing"
                    : "Ready",
            },
          },
        },
      };
    },
  };
  try {
    const store = operationStore(dir);
    const full = await store.planTarget("incident-full", transport, {
      issueKey: "LEL-1",
      via: "10204",
      status: "10218",
    });
    assert.equal(full.state, "AwaitingConfirmation");
    assert.equal(full.firstStep.targetColumn, null);
    const done = await store.confirm(
      "incident-full",
      full.confirmation,
      transport
    );
    assert.equal(done.state, "Completed");
    assert.deepEqual(
      done.steps.map((step) => step.statusId),
      ["10204", "10218"]
    );
    assert.equal(writes.length, 2);

    status = "10532";
    hasSecond = false;
    const partial = await store.planTarget("incident-partial", transport, {
      issueKey: "LEL-1",
      via: "10204",
      status: "10218",
    });
    const stopped = await store.confirm(
      "incident-partial",
      partial.confirmation,
      transport
    );
    assert.equal(stopped.state, "Unknown");
    assert.equal(stopped.steps.length, 1);
    assert.equal(stopped.steps[0].statusId, "10204");
    assert.match(
      stopped.message,
      /ordered route stopped after 1 verified step\(s\): no transition is currently available from status 10204/
    );
    assert.equal(writes.length, 3);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("legacy off-board Trashed plans verify the live choice before REST POST", async () => {
  const { mkdtemp, rm, writeFile } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const { confirmationDigest } =
    await import("../../scripts/jira_protocol/protocol.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-legacy-trash-"));
  let status = "10206";
  let ambiguous = false;
  let posts = 0;
  const transport = {
    async request(req) {
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-1/transitions"
      ) {
        posts += 1;
        status = "10203";
        return { payload: null, response: { status: 204 } };
      }
      if (req.path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 1 } };
      if (req.path.endsWith("transitions.json"))
        return {
          payload: {
            transitions: [
              {
                id: 1,
                name: "Trashed",
                targetStatus: "10203",
                hasTransitionView: false,
              },
              ...(ambiguous
                ? [
                    {
                      id: 2,
                      name: "Archive and trash",
                      targetStatus: "10203",
                      hasTransitionView: false,
                    },
                  ]
                : []),
            ],
          },
        };
      if (req.path.endsWith("allData.json"))
        throw new Error("legacy null-column plans must not read board data");
      assert.equal(req.path, "/rest/api/2/issue/LEL-1");
      return { payload: { key: "LEL-1", fields: { status: { id: status } } } };
    },
  };
  try {
    const operation = {
      kind: "transition",
      issueKey: "LEL-1",
      transitionId: 1,
      transitionName: "Trashed",
      targetColumn: null,
      targetColumnName: null,
      targetStatus: "10203",
    };
    const legacy = {
      kind: "target-status",
      args: { issueKey: "LEL-1", transitionId: 1, targetColumn: null },
      confirmation: confirmationDigest(operation),
      targetStatus: "10203",
      currentStatus: "10206",
    };
    const store = operationStore(dir);
    for (const [id, args] of [
      ["legacy-missing-column", { issueKey: "LEL-1", transitionId: 1 }],
      ["legacy-malformed-id", { ...legacy.args, transitionId: [1] }],
    ]) {
      await writeFile(
        join(dir, `${id}.plan.json`),
        JSON.stringify({ ...legacy, args })
      );
      const incomplete = await store.confirm(
        id,
        legacy.confirmation,
        transport
      );
      assert.equal(incomplete.state, "Failed", id);
      assert.equal(incomplete.preDispatch, true, id);
      assert.equal((await store.status(id)).state, "Failed", id);
      assert.equal(posts, 0, id);
    }

    await writeFile(
      join(dir, "legacy-ambiguous.plan.json"),
      JSON.stringify(legacy)
    );
    ambiguous = true;
    const refused = await store.confirm(
      "legacy-ambiguous",
      legacy.confirmation,
      transport
    );
    assert.equal(refused.state, "Stale");
    assert.equal(refused.preDispatch, true);
    assert.equal(posts, 0);

    await writeFile(join(dir, "legacy.plan.json"), JSON.stringify(legacy));
    ambiguous = false;
    const result = await store.confirm(
      "legacy",
      legacy.confirmation,
      transport
    );
    assert.equal(result.state, "Completed");
    assert.equal(result.readback.statusId, "10203");
    assert.equal(posts, 1);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("legacy pending ordered plan fails stale before any write", async () => {
  const { mkdtemp, rm, writeFile } = await import("node:fs/promises");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { operationStore } = await import("../../scripts/t-jira-store.mjs");
  const dir = await mkdtemp(join(tmpdir(), "t-jira-legacy-"));
  let posts = 0;
  let statusReads = 0;
  let discoveredStatus = "1";
  const start = {
    id: 1,
    name: "Start",
    targetStatus: "4",
    hasTransitionView: false,
  };
  let transitions = [start];
  const transport = {
    async request(req) {
      if (
        req.method === "POST" &&
        req.path === "/rest/api/2/issue/LEL-1/transitions"
      ) {
        posts += 1;
        return { payload: null, response: { status: 204 } };
      }
      if (req.path.endsWith("details.json"))
        return { payload: { key: "LEL-1", id: 1 } };
      if (req.path.endsWith("transitions.json"))
        return { payload: { transitions } };
      if (req.path.endsWith("allData.json"))
        throw new Error("status routes must not read board data");
      assert.equal(req.path, "/rest/api/2/issue/LEL-1");
      const id = statusReads++ === 0 ? "1" : discoveredStatus;
      return { payload: { key: "LEL-1", fields: { status: { id } } } };
    },
  };
  try {
    const legacy = {
      kind: "ordered-target-status",
      args: { issueKey: "LEL-1" },
      targets: ["4", "5"],
      currentStatus: "1",
      firstConfirmation: "legacy-board-column-digest",
      confirmation: "legacy-plan-digest",
    };
    const store = operationStore(dir);
    for (const [id, live, nextStatus = "1"] of [
      ["legacy", [start]],
      [
        "legacy-ambiguous",
        [start, { ...start, id: 2, name: "Alternate start" }],
      ],
      ["legacy-unavailable", []],
      ["legacy-source-drift", [start], "4"],
      ["legacy-source-malformed", [start], ["1"]],
    ]) {
      await writeFile(join(dir, `${id}.plan.json`), JSON.stringify(legacy));
      transitions = live;
      statusReads = 0;
      discoveredStatus = nextStatus;
      const result = await store.confirm(id, legacy.confirmation, transport);
      assert.equal(result.state, "Stale", id);
      assert.equal(result.preDispatch, true, id);
      assert.equal((await store.status(id)).state, "Stale", id);
      assert.equal(posts, 0, id);
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
