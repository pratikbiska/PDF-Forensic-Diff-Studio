// Vite plugin: serve (dev) and copy (build) pdf.js CMaps and standard font
// data so the Compare View can render PDFs using predefined CJK CMaps and
// non-embedded base-14 fonts the same way the backend (MuPDF) renders them.
// Files end up at `${base}pdfjs/cmaps/` and `${base}pdfjs/standard_fonts/`.
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const ASSET_DIRS = ["cmaps", "standard_fonts"];

function pdfjsRoot() {
  return path.dirname(require.resolve("pdfjs-dist/package.json"));
}

export default function pdfjsAssets() {
  let outDir = "dist";
  return {
    name: "pdfjs-assets",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    configureServer(server) {
      const root = pdfjsRoot();
      server.middlewares.use((req, res, next) => {
        const url = (req.url || "").split("?")[0];
        const m = /\/pdfjs\/(cmaps|standard_fonts)\/([^/]+)$/.exec(url);
        if (!m) return next();
        const file = path.join(root, m[1], decodeURIComponent(m[2]));
        if (!file.startsWith(path.join(root, m[1])) || !fs.existsSync(file)) return next();
        res.setHeader("Content-Type", "application/octet-stream");
        fs.createReadStream(file).pipe(res);
      });
    },
    closeBundle() {
      const root = pdfjsRoot();
      for (const dir of ASSET_DIRS) {
        const src = path.join(root, dir);
        if (fs.existsSync(src)) {
          fs.cpSync(src, path.join(outDir, "pdfjs", dir), { recursive: true });
        }
      }
    },
  };
}
