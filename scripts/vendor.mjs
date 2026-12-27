// Copies the parts of PDF.js the viewer uses from node_modules to app/static/pdfjs.
import { cpSync, rmSync } from "node:fs";

const from = "node_modules/pdfjs-dist", to = "app/static/pdfjs";
rmSync(to, { recursive: true, force: true });
for (const [source, target] of [
  ["legacy/build/pdf.min.mjs", "pdf.min.mjs"],
  ["legacy/build/pdf.worker.min.mjs", "pdf.worker.min.mjs"],
  ["legacy/web/pdf_viewer.mjs", "pdf_viewer.mjs"],
  ["legacy/web/pdf_viewer.css", "pdf_viewer.css"],
  ["legacy/web/images", "images"],
  ["cmaps", "cmaps"],
  ["standard_fonts", "standard_fonts"],
  ["wasm", "wasm"],
  ["iccs", "iccs"],
  ["LICENSE", "LICENSE"],
]) cpSync(`${from}/${source}`, `${to}/${target}`, { recursive: true });
