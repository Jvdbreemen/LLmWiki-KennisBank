#!/usr/bin/env bun
/**
 * TASK-274 latency benchmark: in-process TS retrieval versus the current
 * Python hook path (process spawn + retrieval).
 *
 * TS: one long-lived bun:sqlite connection + Ollama HTTP query embed + wiki +
 * memory recall (including frontmatter/usage rerank). The Python side spawns
 * the deployed kb-retrieve.py with a prompt on stdin, pointed at the TEMP
 * vault copy via KENNISBANK_VAULT and with KB_USAGE_DISABLE=1 so it cannot
 * write telemetry to the live vault. Prompts are a deterministic, evenly
 * spaced sample of the two labelled eval sets; only aggregate latencies are
 * printed/written (no question text).
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  embedQuery,
  loadConfig,
  openIndex,
  recallBoth,
  type RecallHit,
  type SchemaInfo,
} from "./recall";
import type { Database } from "bun:sqlite";

interface RefFile {
  layer: "wiki" | "memory";
  results: Array<{ q: string }>;
}

interface SamplePrompt {
  q: string;
  source: "wiki" | "memory";
}

function lesson(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v));
}

function percentile(sorted: number[], p: number): number {
  if (!sorted.length) return NaN;
  const idx = Math.ceil((p / 100) * sorted.length) - 1;
  return sorted[lesson(idx, 0, sorted.length - 1)];
}

function stats(values: number[]): { n: number; min: number; p50: number; p95: number; max: number; mean: number } {
  const s = [...values].sort((a, b) => a - b);
  return {
    n: s.length,
    min: s[0] ?? NaN,
    p50: percentile(s, 50),
    p95: percentile(s, 95),
    max: s[s.length - 1] ?? NaN,
    mean: s.reduce((a, b) => a + b, 0) / (s.length || 1),
  };
}

function evenlySpaced<T>(items: T[], count: number): T[] {
  if (count <= 0 || !items.length) return [];
  if (count >= items.length) return items.slice();
  const out: T[] = [];
  for (let i = 0; i < count; i++) {
    const idx = Math.floor((i * (items.length - 1)) / Math.max(count - 1, 1));
    out.push(items[idx]);
  }
  return out;
}

function hookEnv(vault: string): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v !== undefined) env[k] = v;
  }
  env.KENNISBANK_VAULT = vault;
  env.KB_USAGE_DISABLE = "1";
  return env;
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  const getArg = (name: string): string => {
    const i = argv.indexOf(name);
    return i >= 0 ? (argv[i + 1] ?? "") : "";
  };
  const vault = getArg("--vault");
  const dbPath = getArg("--db");
  const hookPath = getArg("--python-hook");
  const refWildcardCount = Number(getArg("--per-set") || "25");
  const outPath = getArg("--out");
  const flagValues = new Set([vault, dbPath, hookPath, getArg("--per-set"), outPath, getArg("--reps")].filter(Boolean));
  const flagNames = new Set(["--vault", "--db", "--python-hook", "--per-set", "--out", "--reps"]);
  const refFiles = argv.filter((a) => !flagNames.has(a) && !flagValues.has(a));
  const reps = Number(getArg("--reps") || "1");
  if (!vault || !dbPath || !hookPath || !refFiles.length) {
    console.log("usage: bun latency_bench.ts --vault <temp> --db <copy> --python-hook <path> [--per-set 25] ref-wiki.json ref-memory.json");
    process.exitCode = 2;
    return;
  }
  const prompts: SamplePrompt[] = [];
  for (const refPath of refFiles) {
    const ref = JSON.parse(readFileSync(refPath, "utf8")) as unknown as RefFile;
    for (const r of evenlySpaced(ref.results, refWildcardCount)) {
      prompts.push({ q: r.q, source: ref.layer });
    }
  }

  const cfg = loadConfig(vault);
  const opened = openIndex(dbPath);
  if (!opened.ok || !opened.db || !opened.schema) {
    console.log(JSON.stringify({ status: "unusable", code: opened.code, message: opened.message }));
    process.exitCode = 1;
    return;
  }
  const db: Database = opened.db;
  const schema: SchemaInfo = opened.schema;
  const usageDb = join(vault, ".claude", "kb-usage.db");
  const env = hookEnv(vault);

  const runPythonHook = async (prompt: string): Promise<{ ms: number; ok: boolean }> => {
    const t0 = performance.now();
    const proc = Bun.spawn(["python", hookPath], {
      stdin: "pipe",
      stdout: "pipe",
      stderr: "pipe",
      env,
    });
    proc.stdin.write(JSON.stringify({ prompt, session_id: "task274-ts-spike-bench" }));
    await proc.stdin.end();
    const [stdout, stderr, code] = await Promise.all([
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
      proc.exited,
    ]);
    const ms = performance.now() - t0;
    const ok = code === 0 && stdout.trim().length > 0 && stderr.trim().length === 0;
    return { ms, ok };
  };

  // Warm both paths once (not measured): Load model + page cache.
  await embedQuery(prompts[0].q, cfg);
  await runPythonHook(prompts[0].q);

  const tsTotal: number[] = [];
  const tsEmbed: number[] = [];
  const tsRetrieve: number[] = [];
  let tsHits = 0;
  let tsErrors = 0;
  for (let rep = 0; rep < reps; rep++) {
    for (const p of prompts) {
      const t0 = performance.now();
      const qvec = await embedQuery(p.q, cfg);
      const t1 = performance.now();
      let hits: { wiki: RecallHit[]; memory: RecallHit[] } = { wiki: [], memory: [] };
      if (qvec) hits = recallBoth(db, schema, qvec, p.q, cfg, usageDb);
      const t2 = performance.now();
      tsEmbed.push(t1 - t0);
      tsRetrieve.push(t2 - t1);
      tsTotal.push(t2 - t0);
      if (!qvec) tsErrors++;
      tsHits += hits.wiki.length + hits.memory.length;
    }
  }
  db.close();

  const pyTotal: number[] = [];
  let pyErrors = 0;
  for (let rep = 0; rep < reps; rep++) {
    for (const p of prompts) {
      const r = await runPythonHook(p.q);
      pyTotal.push(r.ms);
      if (!r.ok) pyErrors++;
    }
  }

  const result = {
    prompts: prompts.length,
    reps,
    sources: {
      wiki: prompts.filter((p) => p.source === "wiki").length,
      memory: prompts.filter((p) => p.source === "memory").length,
    },
    percentile_method: "nearest-rank on sorted wall-clock samples",
    ts_in_process: {
      total_ms: stats(tsTotal),
      embed_ms: stats(tsEmbed),
      retrieval_ms: stats(tsRetrieve),
      hits_total: tsHits,
      errors: tsErrors,
    },
    python_hook_spawn: {
      total_ms: stats(pyTotal),
      errors: pyErrors,
    },
  };
  console.log(JSON.stringify(result, null, 2));
  if (outPath) await Bun.write(outPath, JSON.stringify(result, null, 2));
}

main().catch((e: unknown) => {
  console.log(JSON.stringify({ status: "unusable", code: "search_error", message: e instanceof Error ? e.message : String(e) }));
  process.exitCode = 1;
});
