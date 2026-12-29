import { createCipheriv, createHash, createPublicKey, publicEncrypt, randomBytes } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
import { managedWikiGrantIds, managedWikiPages } from "./t-jira-auth-local.mjs";

export async function exportWiki(ids, read, args) {
  const [position, spki, output, expected] = args;
  if (args.length !== 4 || !["1", "2", "3"].includes(position) || !output)
    throw Error();
  const key = createPublicKey({ key: Buffer.from(spki, "base64"), type: "spki", format: "der" });
  if (key.asymmetricKeyType !== "rsa" || key.asymmetricKeyDetails.modulusLength < 2048 ||
      key.export({ type: "spki", format: "der" }).toString("base64") !== spki)
    throw Error();
  const secret = randomBytes(32);
  const wrapped = publicEncrypt({ key, oaepHash: "sha256" }, secret);
  const page = Number(position);
  const grant = await ids();
  if (!Array.isArray(grant) || grant.length !== 3 || new Set(grant).size !== 3 ||
      !grant.every(id => typeof id === "string" && /^[1-9]\d*$/.test(id)))
    throw Error();
  if (grant[page - 1] !== expected) throw Error();
  const pages = await read(grant, { htmlFallback: true, page });
  if (!Array.isArray(pages) || pages.length !== 1) throw Error();
  const { id, title, html, storage } = pages[0];
  const body = storage ?? html;
  if (id !== expected || typeof title !== "string" || !title.trim() ||
      (storage != null && html != null) || typeof body !== "string" || !body.trim())
    throw Error();

  const nonce = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", secret, nonce);
  const json = JSON.stringify({ id, title, ...(storage == null ? { html } : { storage }) });
  const envelope = Buffer.concat([
    wrapped, nonce, cipher.update(json, "utf8"), cipher.final(), cipher.getAuthTag(),
  ]);
  await writeFile(output, envelope, { flag: "wx", mode: 0o600 });
  return createHash("sha256").update(envelope).digest("hex");
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    console.log(await exportWiki(managedWikiGrantIds, managedWikiPages, process.argv.slice(2)));
  } catch {
    process.exitCode = 1;
  }
}
