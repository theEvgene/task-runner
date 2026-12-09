import { createHash } from "node:crypto";
import { JiraAmbiguousOutcome, JiraProtocolError } from "./protocol.mjs";
import {
  assertIssueKey,
  comments,
  getIssueState,
} from "./operations-shared.mjs";

export function planComment({ issueKey, fragments }) {
  const key = assertIssueKey(issueKey);
  if (!Array.isArray(fragments) || !fragments.length)
    throw new JiraProtocolError("fragments are required");
  const links = [];
  const rendered = fragments
    .map((f) => {
      if (
        f?.type === "text" &&
        typeof f.text === "string" &&
        f.text &&
        !/[\0]/.test(f.text) &&
        !/\bhttps?:\/\//i.test(f.text)
      )
        return f.text;
      if (
        f?.type === "link" &&
        typeof f.label === "string" &&
        f.label.trim() &&
        !/[\[\]|\r\n\0]/.test(f.label) &&
        typeof f.url === "string" &&
        /^https?:\/\//i.test(f.url) &&
        !/[\[\]|\s\0]/.test(f.url)
      ) {
        try {
          const url = new URL(f.url);
          if (!url.hostname) throw new Error();
        } catch {
          throw new JiraProtocolError("invalid link URL");
        }
        links.push({ label: f.label, url: f.url });
        return `[${f.label}|${f.url}]`;
      }
      throw new JiraProtocolError("invalid comment fragment");
    })
    .join("");
  const marker = `agent-comment-${createHash("sha256").update(`${key}\n${rendered}`).digest("hex").slice(0, 16)}`;
  return {
    issueKey: key,
    body: `{{anchor:${marker}}}${rendered}`,
    marker,
    links,
  };
}

export async function prepareComment(transport, input) {
  const plan = planComment(input);
  await getIssueState(transport, plan.issueKey, ["summary"]);
  const before = await comments(transport, plan.issueKey);
  if (
    before.some(
      (c) =>
        typeof c.body === "string" &&
        c.body.includes(`{{anchor:${plan.marker}}}`)
    )
  )
    throw new JiraProtocolError(
      "comment marker already exists; reconcile before dispatch"
    );
  return { plan, beforeIds: before.map((c) => String(c.id)) };
}

export async function reconcileComment(transport, prepared, commentId) {
  const { plan, beforeIds } = prepared;
  if (
    !/^\d+$/.test(String(commentId ?? "")) ||
    beforeIds.includes(String(commentId))
  )
    return { state: "unknown" };
  const after = await comments(transport, plan.issueKey);
  const found = after.filter(
    (c) => String(c.id) === String(commentId) && c.body === plan.body
  );
  if (found.length !== 1) return { state: "unknown" };
  return {
    state: "completed",
    issueKey: plan.issueKey,
    commentId: String(commentId),
    body: plan.body,
    links: plan.links,
  };
}

export async function dispatchComment(
  transport,
  prepared,
  observeId = async () => {}
) {
  const { plan } = prepared;
  let id;
  try {
    const { payload } = await transport.request({
      method: "POST",
      path: `/rest/api/2/issue/${plan.issueKey}/comment`,
      json: { body: plan.body },
      mutation: true,
    });
    id = payload?.id;
    // Spirit comment returns an acknowledgement, not a JSON comment id.
    // Accept only one new exact body after that acknowledgement; on loss
    // of the acknowledgement the original operation remains Unknown.
    if (transport.executor === "spirit" && !/^\d+$/.test(String(id ?? ""))) {
      const after = await comments(transport, plan.issueKey);
      const matches = after.filter(c => !prepared.beforeIds.includes(String(c.id)) && c.body === plan.body);
      if (matches.length === 1) id = matches[0].id;
    }
    if (/^\d+$/.test(String(id ?? ""))) await observeId(String(id));
  } catch (error) {
    if (!(error instanceof JiraAmbiguousOutcome)) throw error;
    return { state: "unknown" };
  }
  try {
    return await reconcileComment(transport, prepared, id);
  } catch {
    return {
      state: "unknown",
      commentId: /^\d+$/.test(String(id ?? "")) ? String(id) : undefined,
    };
  }
}
