// Probe: can Bun's built-in SQLite load the Python-installed sqlite-vec
// loadable extension on this machine?
import { Database } from "bun:sqlite";

const ext = process.env.KB_VEC0_PATH || "C:/Python312/Lib/site-packages/sqlite_vec/vec0.dll";
const cases: Array<[string, string, string | undefined]> = [
  ["dll + auto entrypoint", ext, undefined],
  ["dll + sqlite3_vec_init", ext, "sqlite3_vec_init"],
  ["no suffix + auto entrypoint", ext.replace(/\.dll$/i, ""), undefined],
];

let failed = 0;
for (const [label, p, entry] of cases) {
  const db = new Database(":memory:");
  try {
    if (entry) db.loadExtension(p, entry);
    else db.loadExtension(p);
    const row = db.query("SELECT vec_version() AS v").get() as unknown as { v: string } | null;
    console.log(`${label}: OK vec_version=${row?.v}`);
  } catch (e: unknown) {
    failed++;
    console.log(`${label}: FAIL ${e instanceof Error ? e.message : String(e)}`);
  } finally {
    db.close();
  }
}
process.exit(failed === cases.length ? 1 : 0);
