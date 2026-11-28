import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { randomUUID } from "node:crypto";

const here = path.dirname(fileURLToPath(import.meta.url));
const DATA_DIR = path.resolve(here, "../data");
const LEADS_FILE = path.join(DATA_DIR, "leads.jsonl");

/**
 * The one seam between "a lead arrived" and "a lead is stored". Right now it
 * logs to stdout and appends a line of JSON; swapping in a database means
 * rewriting this function and nothing else.
 *
 * The file is deliberately append-only JSONL and is gitignored — it exists so
 * an enquiry submitted during a demo is not lost when the terminal scrolls.
 */
export async function saveLead(input) {
  const lead = {
    id: randomUUID(),
    receivedAt: new Date().toISOString(),
    ...input,
  };

  process.stdout.write(
    [
      "",
      "─── new enquiry ──────────────────────────────",
      `  name      ${lead.name}`,
      `  business  ${lead.business}`,
      `  phone     ${lead.phone}`,
      `  email     ${lead.email || "—"}`,
      `  message   ${lead.message || "—"}`,
      `  source    ${lead.source} · ${lead.receivedAt}`,
      "──────────────────────────────────────────────",
      "",
    ].join("\n"),
  );

  try {
    await fs.promises.mkdir(DATA_DIR, { recursive: true });
    await fs.promises.appendFile(LEADS_FILE, `${JSON.stringify(lead)}\n`, "utf8");
  } catch (error) {
    // A failed write must not lose the lead — it is already on stdout.
    console.error(`[leads] could not append to ${LEADS_FILE}:`, error.message);
  }

  return lead;
}
