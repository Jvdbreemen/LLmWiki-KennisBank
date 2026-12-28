#!/usr/bin/env bun
/**
 * TASK-274 parity harness: TS recall search/rerank against Python kb-recall.
 *
 * Consumes the private reference files produced by reference_runner.py (kept in
 * TEMP), runs the TS recall on the same precomputed query vectors so the
 * comparison isolates retrieval and ranking from Ollama jitter, and prints a
 * sanitized aggregate (counts, ratios, score deltas; no questions or paths).
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  cosine,
  embedQuery,
  loadConfig,
  openIndex,
  queryEmbedId,
  recallLayer,
  stemOf,
  type EmbedConfig,
  type RecallHit,
  type SchemaInfo,
} from "./recall";
import type { Database } from "bun:sqlite";

interface RefHit {
  path: string;
  stem: string;
  score: number;
  cos: number | null;
  fts: boolean;
}

interface RefResult {
  q: string;
  type: string;
  expect: string[];
  qvec: number[] | null;
  hits: RefHit[];
}

interface RefFile {
  layer: "wiki" | "memory";
  k: number;
  eval_set: string;
  amount: number;
  seconds: number;
  embed_id: string;
  query_embed_id: string;
  params: Record<string, unknown>;
  results: RefResult[];
}

interface LayerStats {
  layer: string;
  questions: number;
  ordered_equal: number;
  set_equal: number;
  score_both_empty: number;
  score_max_abs_diff: number | null;
  score_mean_abs_diff: number | null;
  score_mismatches_over_1e_6: number;
  python_hit_at_3: number;
  ts_hit_at_3: number;
  only_python_count: number;
  only_ts_count: number;
  ts_first_missing_examples: number[];
  python_score_sample_check: number;
}

function summarizeLayer(layer: string, ref: RefFile, tsHits: RecallHit[][], expectByQ: string[][]): LayerStats {
  let ordered = 0, setEq = 0, bothEmpty = 0, over = 0, pyHit = 0, tsHit = 0;
  let onlyPy = 0, onlyTs = 0;
  let maxDiff: number | null = null;
  let sumDiff = 0, nDiff = 0;
  const missIdx: number[] = [];
  for (let i = 0; i < ref.results.length; i++) {
    const r = ref.results[i];
    const py = r.hits;
    const ts = tsHits[i];
    const pyStems = py.map((h) => h.stem);
    const tsStems = ts.map((h) => stemOf(h.path));
    const pySet = new Set(pyStems);
    const tsSet = new Set(tsStems);
    if (pyStems.length === tsStems.length && pyStems.every((s, j) => s === tsStems[j])) ordered++;
    const sameSet = pyStems.length === tsStems.length && pySet.size === tsSet.size && [...pySet].every((s) => tsSet.has(s));
    if (sameSet) setEq++;
    if (pyStems.length === 0 && tsStems.length === 0) bothEmpty++;
    const expect = new Set(r.expect ?? []);
    if (pyStems.some((s) => expect.has(s))) pyHit++;
    if (tsStems.some((s) => expect.has(s))) tsHit++;
    if (pyStems.length !== tsStems.length || !sameSet) {
      onlyPy += [...pySet].filter((s) => !tsSet.has(s)).length;
      onlyTs += [...tsSet].filter((s) => !pySet.has(s)).length;
      if (missIdx.length < 10) missIdx.push(i);
    }
    // Score comparison aligned by stem on the intersection.
    for (let j = 0; j < tsStems.length; j++) {
      const stem = tsStems[j];
      const pyMatch = py.find((h) => h.stem === stem);
      if (!pyMatch) continue;
      const d = Math.abs(pyMatch.score - ts[j].score);
      if (maxDiff === null || d > maxDiff) maxDiff = d;
      sumDiff += d;
      nDiff++;
      if (d > 1e-6) over++;
    }
  }
  return {
    layer,
    questions: ref.results.length,
    ordered_equal: ordered,
    set_equal: setEq,
    score_both_empty: bothEmpty,
    score_max_abs_diff: maxDiff,
    score_mean_abs_diff: nDiff ? sumDiff / nDiff : null,
    score_mismatches_over_1e_6: over,
    python_hit_at_3: pyHit,
    ts_hit_at_3: tsHit,
    only_python_count: onlyPy,
    only_ts_count: onlyTs,
    ts_first_missing_examples: missIdx,
    python_score_sample_check: 0,
  };
}

async function embedCheck(ref: RefFile, cfg: EmbedConfig, sampleCount: number): Promise<Record<string, unknown>> {
  const maxN = Math.min(sampleCount, ref.results.length);
  let maxAbs = 0, minCos = 1;
  const latencies: number[] = [];
  for (let i = 0; i < maxN; i++) {
    const r = ref.results[i];
    if (!r.qvec) continue;
    const t0 = performance.now();
    const v = await embedQuery(r.q, cfg);
    latencies.push(performance.now() - t0);
    if (!v) continue;
    const c = cosine(v, r.qvec);
    minCos = Math.min(minCos, c);
    for (let j = 0; j < v.length; j++) maxAbs = Math.max(maxAbs, Math.abs(v[j] - r.qvec[j]));
  }
  return {
    checked: maxN,
    min_cosine_vs_python_vector: minCos,
    max_abs_component_diff: maxAbs,
    ts_ollama_embed_ms_avg: latencies.length ? latencies.reduce((a, b) => a + b, 0) / latencies.length : null,
  };
}

function pct(n: number, d: number): string {
  return d ? `${((100 * n) / d).toFixed(2)}%` : "n/a";
}

function printSummary(s: LayerStats, total: number): void {
  console.log(`\n[${s.layer}] n=${s.questions}`);
  console.log(`  ordered_equal=${s.ordered_equal}/${s.questions} (${pct(s.ordered_equal, s.questions)})`);
  console.log(`  set_equal(top${total})=${s.set_equal}/${s.questions} (${pct(s.set_equal, s.questions)})`);
  console.log(`  both_empty=${s.score_both_empty}`);
  console.log(`  score_max_abs_diff=${s.score_max_abs_diff}`);
  console.log(`  score_mean_abs_diff=${s.score_mean_abs_diff}`);
  console.log(`  score_mismatches_over_1e-6=${s.score_mismatches_over_1e_6}`);
  console.log(`  hit@3 python=${s.python_hit_at_3}/${s.questions} (${pct(s.python_hit_at_3, s.questions)}) ts=${s.ts_hit_at_3}/${s.questions} (${pct(s.ts_hit_at_3, s.questions)})`);
  console.log(`  stems only_python=${s.only_python_count} only_ts=${s.only_ts_count}`);
  console.log(`  first_mismatch_question_indices=${JSON.stringify(s.ts_first_missing_examples)}`);
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  const getArg = (name: string): string => {
    const i = argv.indexOf(name);
    return i >= 0 ? (argv[i + 1] ?? "") : "";
  };
  const vault = getArg("--vault");
  const dbPath = getArg("--db");
  const outPath = getArg("--out");
  const embedSample = Number(getArg("--embed-sample") || "5");
  const flagValues = new Set([vault, dbPath, outPath, getArg("--embed-sample")].filter(Boolean));
  const flagNames = new Set(["--vault", "--db", "--out", "--embed-sample"]);
  const refFiles = argv.filter((a) => !flagNames.has(a) && !flagValues.has(a));
  if (!vault || !dbPath || !refFiles.length) {
    console.log("usage: bun parity.ts --db <copy.db> --vault <temp-vault> <ref-wiki.json> <ref-memory.json>");
    process.exitCode = 2;
    return;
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
  const qEmbedId = queryEmbedId(cfg);
  const summaries: Record<string, unknown>[] = [];
  try {
    for (const refPath of refFiles) {
      const ref = JSON.parse(readFileSync(refPath, "utf8")) as unknown as RefFile;
      const layer = ref.layer === "memory" ? "memory" : "wiki";
      const label = `${layer} (${ref.eval_set})`;
      const tsHits: RecallHit[][] = [];
      for (const r of ref.results) {
        if (!r.qvec) { tsHits.push([]); continue; }
        tsHits.push(recallLayer(db, schema, r.qvec, r.q, layer, cfg, usageDb, {
          k: ref.k,
          minCos: layer === "wiki" ? cfg.retrieve_threshold : cfg.memory_threshold,
          fusion: layer === "wiki" ? cfg.wiki_fusion : cfg.memory_fusion,
        }));
      }
      const stats = summarizeLayer(label, ref, tsHits, ref.results.map((r) => r.expect ?? []));
      printSummary(stats, ref.k);
      const embed = await embedCheck(ref, cfg, embedSample);
      console.log(`  ts_embed_check=${JSON.stringify(embed)}`);
      console.log(`  ids: python embed_id=${ref.embed_id} query_embed_id=${ref.query_embed_id === qEmbedId ? "MATCH" : "DIFFERENT"}`);
      summaries.push({ ...stats, embed_check: embed, eval_set: ref.eval_set, k: ref.k, ref_ids_match: ref.query_embed_id === qEmbedId });
    }
    if (outPath) {
      await Bun.write(outPath, JSON.stringify({ schema, embed_id: cfg.model, layers: summaries }, null, 2));
    }
  } finally {
    db.close();
  }
}

main().catch((e: unknown) => {
  console.log(JSON.stringify({ status: "unusable", code: "search_error", message: e instanceof Error ? e.message : String(e) }));
  process.exitCode = 1;
});
