import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import express from "express";

import contactRouter from "./routes/contact.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const CLIENT_DIST = path.resolve(here, "../../client/dist");
const PORT = Number(process.env.PORT) || 3001;

const app = express();
app.disable("x-powered-by");
app.set("trust proxy", 1);
app.use(express.json({ limit: "32kb" }));

/* ---------------------------------------------------------------- API ---- */

app.get("/api/health", (req, res) => {
  res.json({ ok: true, service: "trana-server", time: new Date().toISOString() });
});

app.use("/api/contact", contactRouter);

// Anything else under /api is a mistake, and should say so in JSON rather than
// falling through to the SPA and returning an HTML page to a fetch() call.
app.use("/api", (req, res) => {
  res.status(404).json({ ok: false, message: `No endpoint at ${req.method} ${req.originalUrl}.` });
});

/* ------------------------------------------------------------- client ---- */

const hasBuild = fs.existsSync(path.join(CLIENT_DIST, "index.html"));

if (hasBuild) {
  // Hashed assets can be cached hard; index.html must not be.
  app.use(
    express.static(CLIENT_DIST, {
      index: false,
      maxAge: "1y",
      setHeaders: (res, filePath) => {
        if (filePath.endsWith("index.html")) res.setHeader("Cache-Control", "no-cache");
      },
    }),
  );

  // SPA fallback, written as plain middleware so it does not depend on the
  // wildcard route syntax, which differs between Express 4 and 5.
  app.use((req, res, next) => {
    if (req.method !== "GET" && req.method !== "HEAD") return next();
    res.sendFile(path.join(CLIENT_DIST, "index.html"));
  });
} else {
  app.use((req, res, next) => {
    if (req.method !== "GET" && req.method !== "HEAD") return next();
    res
      .status(503)
      .type("text/plain")
      .send(
        "No client build found.\n\n" +
          "In development, open the Vite dev server instead: http://localhost:5173\n" +
          "To serve the site from here, run `npm run build` at the repo root first.\n",
      );
  });
}

/* -------------------------------------------------------------- errors --- */

app.use((req, res) => {
  res.status(404).json({ ok: false, message: "Not found." });
});

app.use((err, req, res, next) => {
  if (err?.type === "entity.parse.failed") {
    return res.status(400).json({ ok: false, message: "That request was not valid JSON." });
  }
  console.error("[server]", err);
  if (res.headersSent) return next(err);
  return res.status(500).json({ ok: false, message: "Something went wrong on our side." });
});

app.listen(PORT, () => {
  console.log(`\n  trana server  →  http://localhost:${PORT}`);
  console.log(`  contact stub  →  POST /api/contact`);
  console.log(
    hasBuild
      ? `  serving       →  ${CLIENT_DIST}\n`
      : `  client build  →  none yet; use the Vite dev server on :5173\n`,
  );
});
