#!/usr/bin/env bun
/**
 * TASK-274 fail-open probe: unknown schema / unknown version / unusable
 * extension must return a soft "unusable" result, never throw or exit non-zero.
 * All databases are tiny synthetic files under the system temp dir.
 */
import { Database } from "bun:sqlite";
import { mkdirSync, rmSync } from "node:fs";
import { join } from "node:path";
import { detectSchema, openIndex, resolveVec0Extension } from "./recall";

const tmpDir = join(process.env.TEMP ?? "/tmp", "task274-schema-probe");
rmSync(tmpDir, { recursive: true, force: true });
mkdirSync(tmpDir, { recursive: true });

const results: Array<Record<string, unknown>> = [];
const check = (name: string, ok: boolean, detail: unknown): void => {
  results.push({ case: name, pass: ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"} ${name} ${JSON.stringify(detail)}`);
};

// 1. No vec_docs table at all.
const p1 = join(tmpDir, "no-vec.sqlite");
{
  const db = new Database(p1);
  db.exec("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); CREATE TABLE docs(doc_id INTEGER);");
  db.close();
  const r = openIndex(p1);
  check("missing vec_docs fails open", !r.ok && r.code === "schema_unknown", { ok: r.ok, code: r.code });
}

// 2. vec_docs with an unrecognised layout (no embedding float column).
const p2 = join(tmpDir, "unknown-layout.sqlite");
{
  const db = new Database(p2);
  db.exec("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); CREATE TABLE vec_docs(doc_id INTEGER PRIMARY KEY, weird float[4]);");
  db.close();
  const opened = new Database(p2);
  const r = detectSchema(opened);
  opened.close();
  check("unknown vec_docs DDL fails open", !r.ok && r.code === "schema_unknown", r);
}

// 3. Recognisable DDL but unknown future schema_version.
const p3 = join(tmpDir, "future-version.sqlite");
{
  const ext = resolveVec0Extension();
  if (!ext) throw new Error("sqlite-vec extension missing");
  const db = new Database(p3);
  db.loadExtension(ext, "sqlite3_vec_init");
  db.exec("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); CREATE VIRTUAL TABLE vec_docs USING vec0(doc_id INTEGER PRIMARY KEY, layer TEXT PARTITION KEY, embedding float[8], embedding_bit bit[8]);");
  db.query("INSERT INTO meta(key,value) VALUES('schema_version','99')").run();
  db.close();
  const r = openIndex(p3);
  check("future schema_version fails open", !r.ok && r.code === "schema_version_unknown", { ok: r.ok, code: r.code });
}

// 4. Recognisable current-layout DDL with schema_version 3 opens fine ...
const p4 = join(tmpDir, "valid.sqlite");
{
  const ext = resolveVec0Extension();
  if (!ext) throw new Error("sqlite-vec extension missing");
  const db = new Database(p4);
  db.loadExtension(ext, "sqlite3_vec_init");
  db.exec("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); CREATE TABLE docs(doc_id INTEGER PRIMARY KEY, path TEXT, layer TEXT, status TEXT, title TEXT, created TEXT); CREATE VIRTUAL TABLE vec_docs USING vec0(doc_id INTEGER PRIMARY KEY, layer TEXT PARTITION KEY, embedding float[8], embedding_bit bit[8]);");
  for (const [k, v] of [["schema_version", "3"], ["unit_norm", "1"], ["embed_id", "ollama:qwen3-embedding:4b"]]) {
    db.query("INSERT INTO meta(key,value) VALUES(?,?)").run(k, v);
  }
  db.close();
  const r = openIndex(p4);
  check("valid layout opens", r.ok && r.schema?.layout === 3, { ok: r.ok, code: r.code, schema: r.schema });
  r.db?.close();
}

// 5. ... and an unloadable extension path is a soft result too.
{
  const prev = process.env.KB_VEC0_PATH;
  process.env.KB_VEC0_PATH = join(tmpDir, "does-not-exist-vec0.dll");
  const r = openIndex(p4);
  if (prev === undefined) delete process.env.KB_VEC0_PATH;
  else process.env.KB_VEC0_PATH = prev;
  check("unloadable extension fails open", !r.ok && (r.code === "vec0_unavailable" || r.code === "sqlite_vec_missing"), { ok: r.ok, code: r.code });
}

const allPass = results.every((r) => r.pass === true);
console.log(`summary: ${results.filter((r) => r.pass).length}/${results.length} pass`);
process.exitCode = allPass ? 0 : 1;
