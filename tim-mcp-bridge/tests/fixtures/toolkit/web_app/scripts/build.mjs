import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const [html, css, js] = await Promise.all([
  readFile(path.join(root, "src", "index.html"), "utf8"),
  readFile(path.join(root, "src", "styles.css"), "utf8"),
  readFile(path.join(root, "src", "app.js"), "utf8"),
]);

const inlined = html
  .replace(
    '<link rel="stylesheet" href="styles.css">',
    `<style>\n${css}\n</style>`,
  )
  .replace(
    '<script type="module" src="app.js"></script>',
    `<script type="module">\n${js.replaceAll("</script>", "<\\/script>")}\n</script>`,
  );

const dist = path.join(root, "dist");
await mkdir(dist, { recursive: true });
const target = path.join(dist, "index.html");
await writeFile(target, inlined, "utf8");
console.log(`built ${path.relative(root, target)} (${inlined.length} bytes)`);
