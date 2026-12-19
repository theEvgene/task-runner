import { JiraProtocolError } from "./protocol.mjs";

// Jira custom field ids differ per instance, so creation guards classify both
// supplied field ids and live create metadata by stable name/schema patterns.
const STANDARD_TIME_FIELDS = new Set([
  "timeoriginalestimate",
  "timeestimate",
  "aggregatetimeoriginalestimate",
  "aggregatetimeestimate",
  "timespent",
  "aggregatetimespent",
]);

function normalizedText(value) {
  return String(value ?? "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/ё/g, "е")
    .replace(/\s+/g, " ")
    .trim();
}

function compactText(value) {
  return normalizedText(value).replace(/[^a-z0-9а-я]/g, "");
}

const CHECKLIST_PATTERNS = [/checklist/, /check[\s_-]*list/, /чек[\s_-]*лист/];

const ENGINEERING_HOURS_PATTERNS = [
  /engineering[\s_-]*(?:hours?|effort|estimate)/,
  /(?:hours?|effort|estimate)[\s_-]*engineering/,
  /\bengineer(?:ing)?[\s_-]*hours?\b/,
  /\b(?:original|remaining|aggregate)[\s_-]+estimate\b/,
  /\b(?:hours?|effort)[\s_-]*estimate\b/,
  /\bestimate[\s_-]*\(?(?:hours?|effort)\)?/,
  /\btime[\s_-]*estimate\b/,
  /\btime[\s_-]*spent\b/,
  /инженерн[а-я]*[\s_-]*час/,
  /час[а-я]*[\s_-]*инженерн/,
  /оценк[а-я]*[\s_-]*(?:трудозатрат|в\s+час|час)/,
  /трудозатрат/,
  /часы[\s_-]*(?:разработки|разработчик|инженерн)/,
];

const ENGINEERING_HOURS_COMPACT = [
  /time(?:original|remaining)?estimate/,
  /aggregatetime(?:original)?estimate/,
  /timespent/,
  /engineering(?:hours?|effort|estimate)/,
  /engineer(?:ing)?hours?/,
  /hours?engineering/,
  /оценкаинженерн/,
  /инженерн[а-я]*час/,
  /час[а-я]*инженерн/,
  /трудозатрат/,
];

function reasonForToken(raw) {
  const text = normalizedText(raw);
  if (!text) return null;
  if (CHECKLIST_PATTERNS.some((pattern) => pattern.test(text)))
    return "checklist fields are prohibited";
  const compact = compactText(text);
  if (
    STANDARD_TIME_FIELDS.has(compact) ||
    ENGINEERING_HOURS_PATTERNS.some((pattern) => pattern.test(text)) ||
    ENGINEERING_HOURS_COMPACT.some((pattern) => pattern.test(compact))
  )
    return "engineering-hour estimate fields are prohibited";
  return null;
}

export function prohibitedCreateFieldReason(fieldId, fieldMeta = null) {
  const tokens = [fieldId];
  if (fieldMeta && typeof fieldMeta === "object") {
    tokens.push(
      fieldMeta.id,
      fieldMeta.key,
      fieldMeta.name,
      fieldMeta.label,
      fieldMeta.schema?.custom,
      fieldMeta.schema?.system
    );
  }
  for (const token of tokens) {
    const reason = reasonForToken(token);
    if (reason) return reason;
  }
  return null;
}

export function assertAllowedCreateFields(
  fields,
  { metadata = {}, context = "creation payload" } = {}
) {
  for (const fieldId of Object.keys(fields ?? {})) {
    const meta =
      metadata && typeof metadata === "object"
        ? (metadata[fieldId] ?? null)
        : null;
    const reason = prohibitedCreateFieldReason(fieldId, meta);
    if (reason) {
      const label =
        meta && typeof meta === "object"
          ? (meta.name ?? meta.label ?? null)
          : null;
      throw new JiraProtocolError(
        `${context}: field '${fieldId}'${label ? ` (${label})` : ""} is prohibited: ${reason}`
      );
    }
  }
}

export function expectedAssigneeLogin(suppliedFields) {
  const value = suppliedFields?.assignee;
  if (value === undefined || value === null) return null;
  if (typeof value === "string") return value.trim() || null;
  if (typeof value === "object") {
    const name = value.name ?? value.key;
    return typeof name === "string" && name.trim() ? name.trim() : null;
  }
  const text = String(value).trim();
  return text || null;
}

export function actualAssigneeLogin(value) {
  if (value === undefined || value === null) return null;
  if (typeof value === "string") return value.trim() || null;
  if (typeof value === "object") {
    const name = value.name ?? value.key;
    return typeof name === "string" && name.trim() ? name.trim() : null;
  }
  return null;
}
