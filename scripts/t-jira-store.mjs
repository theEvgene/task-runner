import { planTransitionRoute } from "./jira_protocol/route.mjs";
import { resumeOperation } from "./t-jira-store-resume.mjs";
import { executeOrderedRoute } from "./jira_protocol/ordered-route.mjs";
import { createSubtaskBatch } from "./jira_protocol/batch-execute.mjs";
import { randomUUID, createHash } from "node:crypto";
import { link, mkdir, open, readFile, unlink } from "node:fs/promises";
import { join } from "node:path";
import {
  getIssueState,
  validStatusId,
} from "./jira_protocol/operations-shared.mjs";
import {
  planTransition,
  transitionIssue,
} from "./jira_protocol/operations-transition.mjs";
import {
  planComment,
  prepareComment,
  dispatchComment,
} from "./jira_protocol/operations-comment.mjs";
import { assignIssue } from "./jira_protocol/operations-assign.mjs";
import { flagIssue } from "./jira_protocol/operations-flag.mjs";
import {
  matchesEditPlan,
  editIssue,
  planEdit,
} from "./jira_protocol/operations-edit.mjs";
import { createEpic } from "./jira_protocol/operations-epic.mjs";
import { createSubtask } from "./jira_protocol/operations-subtask.mjs";
import {
  ensureStatus,
  planEnsure as planEnsureOperation,
  confirmEnsure,
} from "./jira_protocol/operations-ensure.mjs";

export function validateOpId(id) {
  if (typeof id !== "string" || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(id))
    throw new Error("Invalid op-id");
  return id;
}

const STALE_PRE_DISPATCH =
  /(?:status changed|changed before step|changed during planning|issue state did not report a status id|requires a direct transition|no direct transition to status|no transition is currently available|several transitions reach status|no live status named|not currently available|workflow form|target column|transition was not verified|already has requested flag state|comment marker already exists|no longer matches live metadata|ambiguous subtask matches|parent issue is a subtask|absent from the live|not a live LEL subtask|multiple subtask issue types|parent issue is not in the LEL project)/i;

export function operationStore(root) {
  const path = (id, suffix) => join(root, `${validateOpId(id)}.${suffix}.json`);
  const read = async (id, suffix) =>
    JSON.parse(await readFile(path(id, suffix), "utf8"));
  async function readOptional(id, suffix) {
    try {
      return await read(id, suffix);
    } catch (error) {
      if (error?.code === "ENOENT") return null;
      throw error;
    }
  }
  async function exclusive(id, suffix, value) {
    await mkdir(root, { recursive: true });
    const file = await open(path(id, suffix), "wx", 0o600);
    try {
      await file.writeFile(JSON.stringify(value));
      await file.sync();
    } finally {
      await file.close();
    }
  }
  async function publish(id, suffix, record) {
    const temporarySuffix = `${suffix}-${randomUUID()}`;
    const temporary = path(id, temporarySuffix);
    try {
      await exclusive(id, temporarySuffix, record);
      await link(temporary, path(id, suffix));
    } finally {
      await unlink(temporary).catch(() => {});
    }
    return record;
  }
  async function publishResult(id, record) {
    try {
      return await publish(id, "result", record);
    } catch (error) {
      if (error?.code === "EEXIST") return read(id, "result");
      throw error;
    }
  }
  async function assertUnusedOp(id, suffix) {
    try {
      await readFile(path(id, suffix));
      throw Object.assign(new Error("Operation already exists"), {
        code: "EEXIST",
      });
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
  async function publishPlan(id, record) {
    await assertUnusedOp(id, "result");
    return await publish(id, "plan", record);
  }
  async function publishNoop(id, result) {
    const receipt = { op_id: id, ...result, next_actions: [] };
    await publishPlan(id, { kind: "noop", receipt });
    return receipt;
  }
  return {
    async planBatch(id, transport, args) {
      validateOpId(id);
      const plan = await createSubtaskBatch(transport, {
        ...args,
        verifyMatches: true,
      });
      if (plan.state === "Completed") return await publishNoop(id, plan);
      if (plan.state !== "AwaitingConfirmation") return { op_id: id, ...plan };
      const confirmation = createHash("sha256")
        .update(JSON.stringify({ id, args, digest: plan.confirmation }))
        .digest("hex");
      await publishPlan(id, {
        kind: "batch",
        args,
        batchConfirmation: plan.confirmation,
        confirmation,
      });
      return { op_id: id, ...plan, confirmation };
    },
    async planSubtask(id, transport, args) {
      validateOpId(id);
      const plan = await createSubtask(transport, args);
      if (plan.state !== "AwaitingConfirmation") return { op_id: id, ...plan };
      await publishPlan(id, {
        kind: "subtask",
        args,
        operation: plan.operation,
        confirmation: plan.confirmation,
      });
      return { op_id: id, ...plan };
    },
    async planBacklogIssue(id, transport, args) {
      validateOpId(id);
      const plan = await createEpic(transport, {
        ...args,
        requireBacklog: true,
      });
      if (plan.state !== "AwaitingConfirmation") return { op_id: id, ...plan };
      await publishPlan(id, {
        kind: "backlog-epic",
        args,
        fields: plan.operation.fields,
        confirmation: plan.confirmation,
      });
      return { op_id: id, ...plan };
    },
    async planWrite(id, transport, kind, args) {
      validateOpId(id);
      const plan = await (kind === "assign" ? assignIssue : flagIssue)(
        transport,
        args
      );
      await publishPlan(id, { kind, args, confirmation: plan.confirmation });
      return { op_id: id, ...plan };
    },
    async planEdit(id, transport, args) {
      validateOpId(id);
      const plan = await planEdit(transport, args);
      if (plan.state !== "AwaitingConfirmation")
        return { op_id: id, ...plan, next_actions: [] };
      await publishPlan(id, {
        kind: "edit",
        args,
        operation: plan.operation,
        confirmation: plan.confirmation,
        guard: plan.operation.guard,
        targetHash: plan.targetHash,
      });
      return { op_id: id, ...plan };
    },
    async planComment(id, args) {
      validateOpId(id);
      const comment = planComment(args);
      const confirmation = createHash("sha256")
        .update(JSON.stringify(comment))
        .digest("hex");
      await publishPlan(id, { kind: "comment", comment, args, confirmation });
      return {
        op_id: id,
        state: "AwaitingConfirmation",
        operation: comment,
        confirmation,
      };
    },
    async planTarget(id, transport, args) {
      validateOpId(id);
      if (args.via !== undefined) {
        const targets = [...args.via.split(","), args.status];
        if (targets.some((value) => !/^\d+$/.test(value)))
          throw new Error("Ordered status IDs must be numeric");
        const route = await planTransitionRoute(transport, {
          issueKey: args.issueKey,
          status: targets[0],
        });
        if (
          route.state !== "AwaitingConfirmation" ||
          route.routeResolution !== "direct" ||
          route.target.statusId !== targets[0]
        )
          throw new Error("First ordered target requires a direct transition");
        const step = route.firstStep;
        const stepArgs = {
          issueKey: args.issueKey,
          transitionId: step.transitionId,
          targetColumn: step.targetColumn,
          statusRoute: true,
        };
        const single = await planTransition(transport, stepArgs);
        if (
          single.operation.targetStatus !== targets[0] ||
          single.operation.transitionName !== step.transitionName ||
          single.operation.targetColumnName !== step.targetColumnName
        )
          throw new Error("Live transition changed during planning");
        const confirmation = createHash("sha256")
          .update(
            JSON.stringify({
              targets,
              currentStatus: route.current.statusId,
              firstConfirmation: single.confirmation,
            })
          )
          .digest("hex");
        await publishPlan(id, {
          kind: "ordered-target-status",
          args: { issueKey: args.issueKey },
          targets,
          currentStatus: route.current.statusId,
          firstConfirmation: single.confirmation,
          confirmation,
        });
        return { op_id: id, ...route, targets, confirmation };
      }
      const noDirect =
        "No direct transition to target; to supply intermediates, use --via with numeric status IDs and a numeric --status";
      let route;
      try {
        route = await planTransitionRoute(transport, {
          issueKey: args.issueKey,
          status: args.status,
        });
      } catch (err) {
        if (
          /no direct transition|refusing (?:indirect )?transition/i.test(
            err?.message ?? ""
          )
        )
          throw new Error(noDirect);
        throw err;
      }
      if (route.state === "Completed") return await publishNoop(id, route);
      if (route.routeResolution !== "direct") throw new Error(noDirect);
      const step = route.firstStep;
      const stepArgs = {
        issueKey: args.issueKey,
        transitionId: step.transitionId,
        targetColumn: step.targetColumn,
        statusRoute: true,
      };
      const single = await planTransition(transport, stepArgs);
      if (
        single.operation.targetStatus !== route.target.statusId ||
        single.operation.transitionName !== step.transitionName ||
        single.operation.targetColumnName !== step.targetColumnName
      )
        throw new Error("Live transition changed during planning");
      await publishPlan(id, {
        kind: "target-status",
        args: stepArgs,
        confirmation: single.confirmation,
        targetStatus: route.target.statusId,
        currentStatus: route.current.statusId,
      });
      return { op_id: id, ...route, confirmation: single.confirmation };
    },
    async planEnsure(id, transport, args) {
      validateOpId(id);
      const plan = await planEnsureOperation(transport, args);
      if (plan.state === "Completed") return await publishNoop(id, plan);
      if (plan.state !== "AwaitingConfirmation") return { op_id: id, ...plan };
      await publishPlan(id, {
        kind: "ensure",
        args,
        operation: plan.operation,
        confirmation: plan.confirmation,
        assign: plan.assign ?? null,
        transition: plan.transition ?? null,
        skipped: plan.skipped ?? [],
        current: plan.current,
      });
      return { op_id: id, ...plan };
    },
    async plan(id, transport, args) {
      validateOpId(id);
      const plan = await planTransition(transport, args);
      await publishPlan(id, {
        args,
        confirmation: plan.confirmation,
        targetStatus: plan.operation.targetStatus,
      });
      return { op_id: id, state: "AwaitingConfirmation", ...plan };
    },
    async confirm(id, digest, transport) {
      const plan = await read(id, "plan");
      if (plan.kind === "noop") return plan.receipt;
      if (digest !== plan.confirmation)
        throw new Error("Confirmation digest does not match");
      if (plan.kind === "edit" && !matchesEditPlan(plan))
        throw new Error("Edit plan does not match its confirmed scope");
      const claimPayload = {
        claimed: true,
        ...(plan.kind === "target-status"
          ? {
              intent: plan.args,
              fromStatus: plan.currentStatus,
              targetStatus: plan.targetStatus,
            }
          : {}),
      };
      try {
        await exclusive(id, "claim", claimPayload);
      } catch (error) {
        if (error.code === "EEXIST") return this.status(id);
        throw error;
      }
      let dispatched = false;
      const markDispatched = async () => {
        dispatched = true;
        try {
          await publish(id, "dispatch", { dispatched: true });
        } catch (error) {
          if (error?.code !== "EEXIST") throw error;
        }
      };
      const tracked =
        transport && typeof transport === "object"
          ? new Proxy(transport, {
              get(target, prop) {
                if (prop === "request") {
                  return async (request) => {
                    if (request?.mutation) await markDispatched();
                    return target.request(request);
                  };
                }
                const value = Reflect.get(target, prop, target);
                return typeof value === "function" ? value.bind(target) : value;
              },
            })
          : transport;
      const preDispatchNonComplete = async (result, staleMessage) => {
        if (result.state === "MissingRequiredFields") {
          return await publishResult(id, {
            op_id: id,
            ...result,
            state: "MissingRequiredFields",
            preDispatch: true,
            next_actions: [],
          });
        }
        if (result.state === "Failed") {
          return await publishResult(id, {
            op_id: id,
            ...result,
            state: "Failed",
            preDispatch: true,
            next_actions: [],
          });
        }
        return await publishResult(id, {
          op_id: id,
          state: "Stale",
          preDispatch: true,
          message: staleMessage,
          ...(result.operation ? { operation: result.operation } : {}),
          ...(result.confirmation ? { confirmation: result.confirmation } : {}),
          ...(result.model ? { model: result.model } : {}),
          next_actions: [],
        });
      };
      const finish = async (result, staleMessage) => {
        if (result.state === "Completed")
          return await publishResult(id, {
            op_id: id,
            ...result,
            next_actions: [],
          });
        if (!dispatched)
          return await preDispatchNonComplete(result, staleMessage);
        return this.status(id);
      };
      try {
        if (plan.kind === "ensure")
          return await finish(
            await confirmEnsure(tracked, plan, {
              record: (suffix, value) => publish(id, suffix, value),
              read: (suffix) => readOptional(id, suffix),
            }),
            "Ensure plan changed; create a new operation."
          );
        if (plan.kind === "ordered-target-status") {
          const steps = await executeOrderedRoute(
            tracked,
            {
              issueKey: plan.args.issueKey,
              currentStatus: plan.currentStatus,
              targets: plan.targets,
              firstConfirmation: plan.firstConfirmation,
            },
            {
              beforeStep: (index, intent) =>
                publish(id, `step-${index}-intent`, intent),
              afterStep: (index, result) =>
                publish(id, `step-${index}-result`, result),
            }
          );
          return await publishResult(id, {
            op_id: id,
            state: "Completed",
            steps,
            next_actions: [],
          });
        }
        if (plan.kind === "batch") {
          const result = await createSubtaskBatch(tracked, {
            ...plan.args,
            confirm: plan.batchConfirmation,
            verifyMatches: true,
            journalPath: path(id, "journal"),
          });
          if (result.state === "Completed")
            return await publishResult(id, {
              op_id: id,
              ...result,
              next_actions: [],
            });
          if (!dispatched)
            return await preDispatchNonComplete(
              result,
              "Batch plan changed; create a new operation."
            );
          return { ...(await this.status(id)), batch: result };
        }
        if (plan.kind === "subtask") {
          return await finish(
            await createSubtask(tracked, {
              ...plan.args,
              confirm: digest,
              onCreated: (issueKey) => publish(id, "observation", { issueKey }),
            }),
            "Subtask plan changed; create a new operation."
          );
        }
        if (plan.kind === "backlog-epic") {
          return await finish(
            await createEpic(tracked, {
              ...plan.args,
              requireBacklog: true,
              confirm: digest,
              onCreated: (issueKey) => publish(id, "observation", { issueKey }),
            }),
            "Epic plan changed; create a new operation."
          );
        }
        if (["assign", "flag"].includes(plan.kind)) {
          const operation = plan.kind === "assign" ? assignIssue : flagIssue;
          return await finish(
            await operation(tracked, { ...plan.args, confirm: digest }),
            "Operation plan changed; create a new operation."
          );
        }
        if (plan.kind === "edit") {
          return await finish(
            await editIssue(tracked, {
              ...plan.args,
              expectedGuard: plan.operation.guard,
              confirm: digest,
            }),
            "Edit plan changed; create a new operation."
          );
        }
        if (plan.kind === "comment") {
          const prepared = await prepareComment(tracked, plan.args);
          await publish(id, "prepared", prepared);
          const result = await dispatchComment(tracked, prepared, (commentId) =>
            publish(id, "observation", { commentId })
          );
          return await finish(
            {
              ...result,
              ...(result.state === "completed" ? { state: "Completed" } : {}),
            },
            "Comment plan changed; create a new operation."
          );
        }
        if (plan.kind === "target-status") {
          const live = await getIssueState(tracked, plan.args.issueKey, [
            "status",
          ]);
          const currentStatus = live.fields.status?.id;
          if (
            !validStatusId(currentStatus) ||
            String(currentStatus) !== plan.currentStatus
          ) {
            return await publishResult(id, {
              op_id: id,
              state: "Stale",
              preDispatch: true,
              message: "Issue status changed; create a new operation.",
              next_actions: [],
            });
          }
        }
        return await finish(
          await transitionIssue(tracked, {
            ...plan.args,
            requireUniqueTarget: plan.kind === "target-status",
            expectedTargetStatus: plan.targetStatus,
            confirm: digest,
          }),
          "Transition plan changed; create a new operation."
        );
      } catch (error) {
        const notApplied =
          error?.notApplied === true &&
          (plan.kind === "assign" ||
            (plan.kind === "ensure" &&
              !(await readOptional(id, "ensure-assign-result"))));
        if (!dispatched || notApplied) {
          const stale =
            error?.notApplied !== true &&
            error?.status === undefined &&
            STALE_PRE_DISPATCH.test(String(error?.message ?? ""));
          return await publishResult(id, {
            op_id: id,
            state: stale ? "Stale" : "Failed",
            preDispatch: !dispatched,
            ...(dispatched ? { notApplied: true } : {}),
            ...(error?.status !== undefined
              ? { httpStatus: error.status }
              : {}),
            message: error?.message ?? "Operation failed before dispatch",
            next_actions: [],
          });
        }
        return { ...(await this.status(id)), message: error.message };
      }
    },
    async resume(id, makeTransport) {
      return resumeOperation.call(
        this,
        id,
        makeTransport,
        read,
        publishResult,
        {
          publish,
          readOptional,
        }
      );
    },
    async status(id) {
      try {
        return await read(id, "result");
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
      }
      const plan = await read(id, "plan");
      if (plan.kind === "noop") return plan.receipt;
      if (plan.kind === "ordered-target-status") {
        const steps = [];
        for (let index = 0; index < plan.targets.length; index += 1) {
          try {
            steps.push(await read(id, `step-${index}-result`));
          } catch (error) {
            if (error.code !== "ENOENT") throw error;
            break;
          }
        }
        try {
          await readFile(path(id, "claim"));
          return {
            op_id: id,
            state: "Unknown",
            steps,
            next_actions: [{ kind: "resume", argv: ["resume", "--op-id", id] }],
          };
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
          return { op_id: id, state: "AwaitingConfirmation", steps };
        }
      }
      if (plan.kind === "ensure")
        return await ensureStatus(id, (suffix) => readOptional(id, suffix));
      try {
        await readFile(path(id, "claim"));
        let observation;
        try {
          observation =
            plan.kind === "batch"
              ? await read(id, "journal")
              : await read(id, "observation");
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
        }
        return {
          op_id: id,
          state: "Unknown",
          ...(observation ? { observation } : {}),
          next_actions: [{ kind: "resume", argv: ["resume", "--op-id", id] }],
        };
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
        return { op_id: id, state: "AwaitingConfirmation" };
      }
    },
  };
}
