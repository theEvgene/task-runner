import { batchIdentity } from "./jira_protocol/batch-parse.mjs";
import {
  planSubtaskBatch,
  verifyBatchCandidate,
} from "./jira_protocol/batch-plan.mjs";
import {
  CONTRACT,
  getIssueState,
  validStatusId,
} from "./jira_protocol/operations-shared.mjs";
import { reconcileComment } from "./jira_protocol/operations-comment.mjs";
import { verifyCreatedEpic } from "./jira_protocol/operations-epic.mjs";
import { verifyCreatedSubtask } from "./jira_protocol/operations-subtask.mjs";
import {
  matchesEditPlan,
  editGuardMatches,
  readEditState,
} from "./jira_protocol/operations-edit.mjs";
import { JiraSessionError } from "./t-jira-session.mjs";
import { reconcileEnsure } from "./jira_protocol/operations-ensure.mjs";

export async function resumeOperation(
  id,
  makeTransport,
  read,
  publishResult,
  { publish, readOptional } = {}
) {
  const local = await this.status(id);
  if (local.state !== "Unknown") return local;
  const plan = await read(id, "plan");
  if (plan.kind === "ensure") {
    try {
      const result = await reconcileEnsure(await makeTransport(), plan, {
        record: (suffix, value) => publish(id, suffix, value),
        read: (suffix) => readOptional(id, suffix),
        local,
      });
      if (result.state === "Completed")
        return await publishResult(id, {
          ...result,
          op_id: id,
          next_actions: [],
        });
      return result;
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "ordered-target-status") {
    try {
      const issue = await getIssueState(
        await makeTransport(),
        plan.args.issueKey,
        ["status"]
      );
      const statusId = issue.fields.status?.id;
      if (!validStatusId(statusId)) return local;
      return {
        ...local,
        observation: { statusId: String(statusId) },
        message: "Readback does not establish attribution.",
      };
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return local;
    }
  }
  if (plan.kind === "batch") {
    try {
      const journal = await read(id, "journal");
      if (journal.batchId && journal.batchId !== batchIdentity(plan.args))
        return local;
      const transport = await makeTransport();
      const planned = await planSubtaskBatch(transport, {
        ...plan.args,
        verifyMatches: false,
      });
      if (
        String(journal.resolvedIssueTypeId) !==
        String(planned.operation.issueTypeId)
      )
        return local;
      if (
        journal.itemCount !== undefined &&
        journal.itemCount !== planned.items.length
      )
        return local;
      const verified = [];
      const results = [];
      const seenKeys = new Set();
      for (const item of planned.items) {
        const savedResult = journal.results?.[item.index];
        const pendingEntry =
          journal.unknown?.[item.index] ?? journal.inflight?.[item.index];
        const entry = savedResult ?? pendingEntry;
        if (!entry?.key) continue;
        try {
          await verifyBatchCandidate(
            transport,
            entry.key,
            planned.operation.parentKey,
            planned.model.subtaskType,
            item
          );
          seenKeys.add(entry.key);
          verified.push({ index: item.index, key: entry.key });
          results.push({
            index: item.index,
            summary: item.summary,
            state: savedResult?.state ?? "Created",
            key: entry.key,
            link: entry.link ?? `${CONTRACT.origin}/browse/${entry.key}`,
            ...(pendingEntry ? { resolvedFromUnknown: true } : {}),
          });
        } catch (error) {
          if (error instanceof JiraSessionError) throw error;
          /* An unverifiable key remains unknown. */
        }
      }
      const latest = await this.status(id);
      if (
        latest.state !== "Unknown" ||
        JSON.stringify(latest.observation) !== JSON.stringify(journal)
      )
        return latest;
      if (
        verified.length === planned.items.length &&
        seenKeys.size === planned.items.length
      ) {
        return await publishResult(id, {
          op_id: id,
          state: "Completed",
          operation: planned.operation,
          confirmation: plan.confirmation,
          model: planned.model,
          items: planned.items,
          results,
          reconciliation: { verified, state: "success" },
          writes: 0,
          handoff: [],
          next_actions: [],
        });
      }
      return {
        ...latest,
        reconciliation: {
          verified,
          state: verified.length ? "partial" : "unknown",
        },
      };
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "subtask") {
    try {
      const observation = await read(id, "observation");
      const result = await verifyCreatedSubtask(
        await makeTransport(),
        observation.issueKey,
        plan.operation.parentKey,
        { id: plan.operation.issueTypeId },
        plan.operation.fields
      );
      return await publishResult(id, {
        op_id: id,
        ...result,
        next_actions: [],
      });
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "backlog-epic") {
    try {
      const observation = await read(id, "observation");
      const result = await verifyCreatedEpic(
        await makeTransport(),
        observation.issueKey,
        plan.fields,
        { requireBacklog: true }
      );
      return await publishResult(id, {
        op_id: id,
        ...result,
        next_actions: [],
      });
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "edit") {
    try {
      const { operation } = plan;
      if (!matchesEditPlan(plan))
        return {
          ...local,
          message:
            "Edit plan no longer matches its confirmed digest and guard; create a new operation.",
        };
      const checklist = operation.changes.clearChecklist ?? [];
      const current = await readEditState(
        await makeTransport(),
        operation.issueKey,
        checklist
      );
      const latest = await this.status(id);
      if (latest.state !== "Unknown") return latest;
      const guardMatches = editGuardMatches(current.guard, operation.guard);
      if (
        guardMatches &&
        current.hash === operation.targetHash &&
        (operation.changes.description === undefined ||
          current.description === operation.changes.description) &&
        checklist.every((field) => current.checklist[field] === null)
      )
        return await publishResult(id, {
          op_id: id,
          state: "Completed",
          operation,
          confirmation: plan.confirmation,
          targetHash: operation.targetHash,
          readback: {
            description: current.description,
            checklist: current.checklist,
          },
          reconciliation: { verified: true, state: "success" },
          writes: 0,
          next_actions: [],
        });
      return {
        ...latest,
        observation: {
          currentHash: current.hash,
          targetHash: operation.targetHash,
          guardMatches,
        },
        message:
          "Readback does not establish attribution; never replay the edit.",
      };
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "assign" || plan.kind === "flag") {
    try {
      const field = plan.kind === "assign" ? "assignee" : "customfield_10641";
      const issue = await getIssueState(
        await makeTransport(),
        plan.args.issueKey,
        [field]
      );
      const value = issue.fields[field];
      const observed =
        plan.kind === "assign"
          ? (value?.name ?? value?.key ?? null)
          : value === null
            ? false
            : Array.isArray(value)
              ? value.length > 0
              : null;
      return {
        ...local,
        observation: {
          [plan.kind === "assign" ? "assignee" : "flag"]: observed,
        },
        message:
          "Observed state does not establish attribution or confirm a new comment.",
      };
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      return this.status(id);
    }
  }
  if (plan.kind === "comment") {
    try {
      const prepared = await read(id, "prepared");
      const observation = await read(id, "observation");
      const result = await reconcileComment(
        await makeTransport(),
        prepared,
        observation.commentId
      );
      if (result.state === "completed")
        return await publishResult(id, {
          op_id: id,
          ...result,
          state: "Completed",
          next_actions: [],
        });
    } catch (error) {
      if (error instanceof JiraSessionError) throw error;
      /* Insufficient evidence remains unknown. */
    }
    return this.status(id);
  }
  if (!plan.targetStatus) return local;
  try {
    const issue = await getIssueState(
      await makeTransport(),
      plan.args.issueKey,
      ["status"]
    );
    const statusId = issue.fields.status?.id;
    if (!validStatusId(statusId)) return local;
    const latest = await this.status(id);
    if (latest.state !== "Unknown") return latest;
    return {
      ...local,
      observation: {
        statusId: String(statusId),
        targetStatus: plan.targetStatus,
        targetObserved: String(statusId) === plan.targetStatus,
      },
      message: "Readback does not establish attribution.",
    };
  } catch (error) {
    if (error instanceof JiraSessionError) throw error;
    return this.status(id);
  }
}
