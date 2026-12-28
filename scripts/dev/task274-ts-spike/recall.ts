#!/usr/bin/env bun
/**
 * TASK-274 spike: read-only TypeScript recall over a KennisBank kb-index.db.
 *
 * This is an isolated research prototype under scripts/dev/ (ADR-012). It is
 * NOT deployed and no production script imports it.
 *
 * Scope of this prototype:
 *   - opens a copied kb-index.db read-only with bun:sqlite + sqlite-vec;
 *   - detects the vector table layout (1/2/3) from the stored DDL and fails
 *     open ("unusable", no throw) on an unknown schema or a missing extension;
 *   - embeds a query through Ollama HTTP with the same payload, query prefix
 *     and num_ctx as scripts/_embeddings.embed_query;
 *   - mirrors _kbindex.search() for one layer (vec0 KNN, the layout-3 bit
 *     shortlist, FTS5 lexical arm, rrf/cos/minmax fusion, cosine gate) and
 *     kb-recall/rerank's post-search memory status filter and reweighting.
 *
 * Deliberately not implemented in this bounded spike: graph-neighbour
 * expansion, doc_sources coupling weighting (off by default) and snippet
 * extraction. Those do not change the top-3 hit sets/scores measured here.
 */
import { Database } from "bun:sqlite";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

export type ErrorCode =
  | "ok"
  | "schema_unknown"
  | "schema_version_unknown"
  | "vec0_unavailable"
  | "sqlite_vec_missing"
  | "extension_loading_unsupported"
  | "embed_mismatch"
  | "index_stamp_missing"
  | "embed_unavailable"
  | "search_error";

export interface UsageStats {
  last_used: string;
  noise: number;
  injected: number;
}

export interface Hit {
  path: string;
  layer: string;
  status: string;
  title: string;
  created: string;
  score: number;
  cos: number | null;
  fts: boolean;
  doc_id: number;
}

export interface RecallHit extends Omit<Hit, "status" | "fts"> {
  score: number;
  pre_rerank_score: number;
}

export interface SchemaInfo {
  layout: 1 | 2 | 3;
  schema_version: string | null;
  dim: number;
  has_bits: boolean;
  has_partition: boolean;
}

export interface OpenResult {
  ok: boolean;
  code: ErrorCode;
  message: string;
  db?: Database;
  schema?: SchemaInfo;
  extension_path?: string;
}

export interface EmbedConfig {
  provider: string;
  model: string;
  endpoint: string;
  query_prefix: string;
  num_ctx: number;
  keep_alive: number;
  retrieve_top_n: number;
  retrieve_threshold: number;
  memory_top_n: number;
  memory_threshold: number;
  wiki_fusion: string;
  memory_fusion: string;
  retrieve_expand: boolean;
}

interface VecDocRow {
  doc_id: number;
  path: string;
  layer: string;
  status: string;
  title: string;
  created: string;
}

interface KnnRow {
  doc_id: number;
  distance: number;
}

interface MetaRow {
  doc_id: number;
  path: string;
  layer: string;
  status: string;
  title: string;
  created: string;
}

const VEC0_MAX_K = 4096;
const LAYER_POOL_FLOOR = 20;
const LAYER_POOLS: Record<string, number> = { wiki: VEC0_MAX_K };
const LAYER_SHORTLIST = 200;
const SHORTLIST_MIN_DIM = 2560;
const SHORTLIST_PER_POOL = 10;
const SHORTLIST_MIN_LAYER = 2000;
const MINMAX_W_VEC = 0.7;
const MINMAX_W_FTS = 0.3;
const MEMORY_STATUSES = new Set(["unverified", "current", "superseded", "retracted", "expired"]);
const HALF_LIFE_DAYS: Record<string, number> = { feit: 365, voorkeur: 180, procedure: 365, beslissing: 730 };
const DEFAULT_HALF_LIFE = 365;
const RECENCY_FLOOR = 0.6;
const TRUST_RANK: Record<string, number> = {
  getypt: 2,
  "cc-sessie": 1,
  import: 1,
  autoresearch: 1,
  audio: 1,
  agent: 0,
};

function errMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function loadConfig(vaultRoot: string): EmbedConfig {
  let cfg: Record<string, unknown> = {};
  const file = join(vaultRoot, ".claude", "kennisbank-embed.json");
  try {
    if (existsSync(file)) {
      const parsed: unknown = JSON.parse(readFileSync(file, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        cfg = parsed as Record<string, unknown>;
      }
    }
  } catch {
    cfg = {};
  }
  const env = process.env;
  const str = (envName: string, key: string, fallback: string): string => {
    const ev = env[envName];
    if (ev !== undefined && ev.trim()) return ev.trim();
    const fv = cfg[key];
    if (typeof fv === "string" && fv.trim()) return fv.trim();
    return fallback;
  };
  const num = (envName: string, key: string, fallback: number): number => {
    const raw = env[envName] ?? (typeof cfg[key] === "number" || typeof cfg[key] === "string" ? String(cfg[key]) : "");
    if (!String(raw).trim()) return fallback;
    const n = Number(String(raw).trim().replace(",", "."));
    return Number.isFinite(n) ? n : fallback;
  };
  const provider = str("KB_EMBED_PROVIDER", "provider", "ollama").toLowerCase();
  const model = str("KB_EMBED_MODEL", "model", provider === "ollama"
    ? (env.OLLAMA_EMBED_MODEL?.trim() || "qwen3-embedding:4b")
    : "text-embedding-3-small");
  const endpoint = str("KB_EMBED_ENDPOINT", "endpoint", "http://localhost:11434").replace(/\/+$/, "");
  const qpEnv = env.KB_EMBED_QUERY_PREFIX;
  const qpCfg = cfg.query_prefix;
  const query_prefix = qpEnv !== undefined ? qpEnv : (typeof qpCfg === "string" ? qpCfg : "");
  const keepAliveRaw = env.KB_EMBED_KEEP_ALIVE?.trim();
  const keep_alive = keepAliveRaw ? Number(keepAliveRaw) : -1;
  return {
    provider,
    model,
    endpoint,
    query_prefix,
    num_ctx: num("KB_EMBED_NUM_CTX", "num_ctx", 2048),
    keep_alive: Number.isFinite(keep_alive) ? keep_alive : -1,
    retrieve_top_n: num("KB_RETRIEVE_TOP_N", "retrieve_top_n", 3),
    retrieve_threshold: num("KB_RETRIEVE_THRESHOLD", "retrieve_threshold", 0.5),
    memory_top_n: num("KB_RECALL_TOP_N", "memory_top_n", 3),
    memory_threshold: num("KB_MEMORY_THRESHOLD", "memory_threshold", 0.45),
    wiki_fusion: env.KB_WIKI_FUSION || String(cfg.wiki_fusion ?? "minmax"),
    memory_fusion: env.KB_MEMORY_FUSION || String(cfg.memory_fusion ?? "cos"),
    retrieve_expand: num("KB_RETRIEVE_EXPAND", "retrieve_expand", 1) !== 0,
  };
}

export function queryEmbedId(cfg: EmbedConfig): string {
  const base = `${cfg.provider}:${cfg.model}`;
  return base + (cfg.query_prefix ? `+q:${cfg.query_prefix}` : "");
}

export function embedId(cfg: EmbedConfig): string {
  // This spike only implements the local ollama provider; its document prefix
  // is empty on the measured vault.
  return `${cfg.provider}:${cfg.model}`;
}

/** Locate sqlite-vec the same way scripts/_kbindex.vec0_extension does. */
export function resolveVec0Extension(): string | null {
  const envPath = process.env.KB_VEC0_PATH?.trim();
  if (envPath) return envPath;
  const candidates = [
    "C:/Python312/Lib/site-packages/sqlite_vec/vec0.dll",
    "/usr/lib/python3/dist-packages/sqlite_vec/vec0.so",
  ];
  for (const c of candidates) if (existsSync(c)) return c;
  try {
    const proc = Bun.spawnSync([
      "python", "-c",
      "import importlib.util,os; s=importlib.util.find_spec('sqlite_vec'); print(os.path.join(os.path.dirname(s.origin),'vec0'))",
    ]);
    const out = proc.stdout.toString().trim();
    if (proc.exitCode === 0 && out) {
      const full = process.platform === "win32" && !out.toLowerCase().endsWith(".dll") ? `${out}.dll` : out;
      if (existsSync(full)) return full;
    }
  } catch {
    // fall through
  }
  return null;
}

/** Read the layout from the stored vec_docs DDL; null when unrecognised. */
export function detectSchema(db: Database): { ok: true; info: SchemaInfo } | { ok: false; code: ErrorCode; message: string } {
  let sql = "";
  try {
    const row = db.query("SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_docs'").get() as { sql?: string } | null;
    sql = row?.sql ?? "";
  } catch (e: unknown) {
    return { ok: false, code: "schema_unknown", message: `vec_docs DDL unreadable: ${errMessage(e)}` };
  }
  if (!sql) return { ok: false, code: "schema_unknown", message: "vec_docs table is missing" };
  const floatMatch = /\bembedding\s+float\s*\[\s*(\d+)\s*\]/i.exec(sql);
  if (!floatMatch) return { ok: false, code: "schema_unknown", message: "vec_docs has no embedding float[N] column" };
  const dim = Number(floatMatch[1]);
  if (!Number.isInteger(dim) || dim <= 0) return { ok: false, code: "schema_unknown", message: "invalid embedding dimension" };
  const has_bits = /\bembedding_bit\s+bit\s*\[/i.test(sql);
  const has_partition = /\blayer\s+text\s+partition\s+key\b/i.test(sql);
  if (has_bits && !has_partition) return { ok: false, code: "schema_unknown", message: "bit column without layer partition" };
  const layout: 1 | 2 | 3 = has_bits ? 3 : has_partition ? 2 : 1;
  let schema_version: string | null = null;
  try {
    const mr = db.query("SELECT value FROM meta WHERE key='schema_version'").get() as { value?: string } | null;
    schema_version = mr?.value ?? null;
    if (schema_version !== null) {
      const parsed = Number(schema_version);
      if (!Number.isInteger(parsed) || parsed < 1 || parsed > 3) {
        return { ok: false, code: "schema_version_unknown", message: `unsupported meta.schema_version=${schema_version}` };
      }
    }
  } catch {
    // a layout-1 index may predate the meta table; the DDL already answered
  }
  return { ok: true, info: { layout, schema_version, dim, has_bits, has_partition } };
}

export function openIndex(dbPath: string): OpenResult {
  if (!existsSync(dbPath)) return { ok: false, code: "schema_unknown", message: `index not found: ${dbPath}` };
  const ext = resolveVec0Extension();
  if (!ext) return { ok: false, code: "sqlite_vec_missing", message: "sqlite-vec loadable extension not found" };
  let db: Database | null = null;
  try {
    db = new Database(dbPath, { readonly: true });
    try {
      db.loadExtension(ext, "sqlite3_vec_init");
    } catch (e: unknown) {
      const msg = errMessage(e).toLowerCase();
      const code: ErrorCode = msg.includes("vec0") ? "vec0_unavailable"
        : msg.includes("load_extension") || msg.includes("load extension") ? "extension_loading_unsupported"
        : "vec0_unavailable";
      db.close();
      return { ok: false, code, message: errMessage(e) };
    }
    const detected = detectSchema(db);
    if (!detected.ok) {
      db.close();
      return { ok: false, code: detected.code, message: detected.message };
    }
    return { ok: true, code: "ok", message: "", db, schema: detected.info, extension_path: ext };
  } catch (e: unknown) {
    try { db?.close(); } catch { /* ignore */ }
    return { ok: false, code: "search_error", message: errMessage(e) };
  }
}

export async function embedQuery(text: string, cfg: EmbedConfig, timeoutMs = 5000): Promise<number[] | null> {
  const trimmed = (text ?? "").trim();
  if (!trimmed) return null;
  if (cfg.provider !== "ollama") return null; // spike scope: local Ollama only
  const prefix = cfg.query_prefix ? cfg.query_prefix.replace(/\\n/g, "\n") : "";
  const prompt = prefix + trimmed;
  try {
    const resp = await fetch(`${cfg.endpoint}/api/embeddings`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        model: cfg.model,
        prompt,
        keep_alive: cfg.keep_alive,
        options: { num_ctx: cfg.num_ctx },
      }),
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!resp.ok) return null;
    const data: unknown = await resp.json();
    if (!data || typeof data !== "object") return null;
    const rec = data as { embedding?: unknown; embeddings?: unknown };
    if (Array.isArray(rec.embedding) && rec.embedding.every((v) => typeof v === "number")) {
      return rec.embedding as number[];
    }
    if (Array.isArray(rec.embeddings) && Array.isArray(rec.embeddings[0])) {
      const first = rec.embeddings[0] as unknown[];
      if (first.every((v) => typeof v === "number")) return first as number[];
    }
    return null;
  } catch {
    return null;
  }
}

export function cosine(a: number[], b: number[]): number {
  if (!a.length || a.length !== b.length) return 0;
  let dot = 0, na = 0, nb = 0;
  for (let i = 0; i < a.length; i++) {
    dot += a[i] * b[i];
    na += a[i] * a[i];
    nb += b[i] * b[i];
  }
  const den = Math.sqrt(na) * Math.sqrt(nb);
  return den === 0 ? 0 : dot / den;
}

function unit(vector: number[]): number[] {
  let norm = 0;
  for (const x of vector) norm += x * x;
  norm = Math.sqrt(norm);
  if (norm === 0) return vector.slice();
  return vector.map((x) => x / norm);
}

function serialize(vector: number[]): Uint8Array {
  const f = new Float32Array(vector.length);
  for (let i = 0; i < vector.length; i++) f[i] = vector[i];
  return new Uint8Array(f.buffer, f.byteOffset, f.byteLength);
}

function cosineFromL2(distance: number): number {
  return 1 - (distance * distance) / 2;
}

function rrf(rankings: number[][]): Map<number, number> {
  const scores = new Map<number, number>();
  for (const ranking of rankings) {
    for (let rank = 0; rank < ranking.length; rank++) {
      const id = ranking[rank];
      scores.set(id, (scores.get(id) ?? 0) + 1 / (60 + rank));
    }
  }
  return scores;
}

function minmax(values: Map<number, number>): Map<number, number> {
  const out = new Map<number, number>();
  if (!values.size) return out;
  let lo = Infinity, hi = -Infinity;
  for (const v of values.values()) {
    if (v < lo) lo = v;
    if (v > hi) hi = v;
  }
  if (hi - lo <= 0) {
    for (const k of values.keys()) out.set(k, 1.0);
    return out;
  }
  for (const [k, v] of values) out.set(k, (v - lo) / (hi - lo));
  return out;
}

export function ftsExpr(queryText: string): string {
  const tokens = (queryText ?? "").toLowerCase().match(/[\p{L}\p{N}_]{4,}/gu) ?? [];
  return tokens.join(" OR ");
}

function layerPool(k: number, layer: string): number {
  const pool = LAYER_POOLS[layer] ?? LAYER_POOL_FLOOR;
  return Math.min(Math.max(pool, Math.trunc(k), 1), VEC0_MAX_K);
}

function layerShortlist(): number {
  const raw = process.env.KB_LAYER_SHORTLIST;
  if (raw) {
    const n = Number(raw);
    if (Number.isInteger(n) && n >= 0) return Math.min(n, VEC0_MAX_K);
  }
  return LAYER_SHORTLIST;
}

function layerSlots(db: Database, layer: string): number {
  try {
    const row = db.query("SELECT sum(size) AS s FROM vec_docs_chunks WHERE partition00 = ?").get(layer) as { s?: number | null } | null;
    return Number(row?.s ?? 0);
  } catch {
    return 0;
  }
}

function knn(db: Database, blob: Uint8Array, pool: number, layer: string | null): KnnRow[] {
  try {
    if (layer === null) {
      return db.query("SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? ORDER BY distance LIMIT ?")
        .all(blob, pool) as unknown as KnnRow[];
    }
    return db.query("SELECT doc_id, distance FROM vec_docs WHERE embedding MATCH ? AND layer = ? ORDER BY distance LIMIT ?")
      .all(blob, layer, pool) as unknown as KnnRow[];
  } catch {
    return [];
  }
}

function knnShortlist(db: Database, blob: Uint8Array, pool: number, layer: string, shortlist: number): KnnRow[] {
  const idRows = db.query(
    "SELECT doc_id FROM vec_docs WHERE embedding_bit MATCH vec_quantize_binary(?) AND layer = ? ORDER BY distance LIMIT ?",
  ).all(blob, layer, shortlist) as unknown as Array<{ doc_id: number }>;
  const ids = idRows.map((r) => r.doc_id);
  if (!ids.length) return [];
  const rows = db.query(
    `SELECT doc_id, vec_distance_L2(embedding, ?) AS distance FROM vec_docs WHERE doc_id IN (${ids.map((i) => Math.trunc(i)).join(",")})`,
  ).all(blob) as unknown as KnnRow[];
  rows.sort((a, b) => a.distance - b.distance);
  const head = rows.slice(0, pool + 1);
  for (let i = 0; i < head.length - 1; i++) {
    if (head[i].distance === head[i + 1].distance) return knn(db, blob, pool, layer);
  }
  return rows.slice(0, pool);
}

export function searchLayer(
  db: Database,
  schema: SchemaInfo,
  qvec: number[],
  queryText: string,
  opts: { layer: string; k: number; minCos?: number; fusion?: string },
): Hit[] {
  const { layer, k, minCos = 0, fusion = "rrf" } = opts;
  if (!qvec.length) return [];
  // Single-layer search stays inside its partition only on layout 2 and 3.
  const partitioned = schema.layout >= 2;
  const total = (db.query("SELECT count(*) AS n FROM docs").get() as { n: number }).n;
  let limit: number;
  if (!partitioned) limit = Math.min(Math.max(k * 4, 20, total), VEC0_MAX_K);
  else limit = layerPool(k, layer);
  const blob = serialize(unit(qvec));
  const dim = Math.floor(blob.length / 4);
  let shortlist = 0;
  if (partitioned && schema.layout >= 3 && dim >= SHORTLIST_MIN_DIM) shortlist = layerShortlist();
  if (limit * SHORTLIST_PER_POOL > shortlist) shortlist = 0;
  if (shortlist && layerSlots(db, layer) <= SHORTLIST_MIN_LAYER) shortlist = 0;
  const vecRows = partitioned && shortlist
    ? knnShortlist(db, blob, limit, layer, shortlist)
    : knn(db, blob, limit, partitioned ? layer : null);
  const vecRanking = vecRows.map((r) => r.doc_id);
  const cosById = new Map<number, number>();
  for (const r of vecRows) cosById.set(r.doc_id, cosineFromL2(r.distance));
  const rankings: number[][] = [vecRanking];
  let ftsIds = new Set<number>();
  let ftsRanking: number[] = [];
  const memoryOnly = layer === "memory";
  const ftsAllowed = !memoryOnly || process.env.KB_MEMORY_FTS === "1";
  const expr = ftsAllowed ? ftsExpr(queryText) : "";
  if (expr) {
    try {
      const rows = partitioned
        ? db.query(
          "SELECT fts_docs.rowid AS id FROM fts_docs JOIN docs ON docs.doc_id = fts_docs.rowid " +
          "WHERE fts_docs MATCH ? AND docs.layer = ? ORDER BY fts_docs.rank LIMIT ?",
        ).all(expr, layer, limit) as unknown as Array<{ id: number }>
        : db.query("SELECT rowid AS id FROM fts_docs WHERE fts_docs MATCH ? ORDER BY rank LIMIT ?")
          .all(expr, limit) as unknown as Array<{ id: number }>;
      ftsRanking = rows.map((r) => r.id);
      rankings.push(ftsRanking);
      ftsIds = new Set(ftsRanking);
    } catch {
      // FTS syntax error -> vector arm only, like _kbindex.search
    }
  }
  let fused: Map<number, number>;
  if (fusion === "cos") {
    const order: number[] = [];
    const seen = new Set<number>();
    for (const id of [...vecRanking, ...[...ftsIds].sort((a, b) => a - b)]) {
      if (!seen.has(id)) { seen.add(id); order.push(id); }
    }
    let floorCos = 0;
    if (cosById.size) {
      floorCos = Infinity;
      for (const c of cosById.values()) if (c < floorCos) floorCos = c;
    }
    const pairs = order.map((id) => [id, cosById.get(id)] as [number, number | undefined]);
    pairs.sort((a, b) => -((b[1] ?? -1) - (a[1] ?? -1)));
    fused = new Map<number, number>();
    for (const [id, c] of pairs) fused.set(id, c ?? floorCos);
  } else if (fusion === "minmax") {
    const armScores: Array<Map<number, number>> = [];
    const weights: number[] = [];
    if (cosById.size) { armScores.push(minmax(cosById)); weights.push(MINMAX_W_VEC); }
    if (ftsIds.size) {
      const ftsList = ftsRanking.length ? ftsRanking : [...ftsIds].sort((a, b) => a - b);
      const n = ftsList.length;
      const pos = new Map<number, number>();
      ftsList.forEach((id, idx) => pos.set(id, 1 - idx / Math.max(n - 1, 1)));
      armScores.push(minmax(pos));
      weights.push(MINMAX_W_FTS);
    }
    const totalW = weights.reduce((a, b) => a + b, 0) || 1;
    fused = new Map<number, number>();
    armScores.forEach((arm, i) => {
      for (const [id, v] of arm) fused.set(id, (fused.get(id) ?? 0) + (weights[i] / totalW) * v);
    });
  } else {
    fused = rrf(rankings);
  }
  if (!fused.size) return [];
  const ids = [...fused.keys()];
  const placeholders = ids.map(() => "?").join(",");
  const metaRows = db.query(
    `SELECT doc_id, path, layer, status, title, created FROM docs WHERE doc_id IN (${placeholders})`,
  ).all(...ids) as unknown as MetaRow[];
  const meta = new Map<number, MetaRow>();
  for (const r of metaRows) meta.set(r.doc_id, r);
  let gate = 0;
  if (minCos > 0) {
    let unitNorm = "0";
    try {
      const r = db.query("SELECT value FROM meta WHERE key='unit_norm'").get() as { value?: string } | null;
      unitNorm = r?.value ?? "0";
    } catch { /* keep closed gate */ }
    gate = unitNorm === "1" ? minCos : 0;
  }
  const out: Hit[] = [];
  for (const [docId, score] of fused) {
    const row = meta.get(docId);
    if (!row) continue;
    if (row.layer !== layer) continue;
    if (row.status !== "current") continue;
    const cos = cosById.has(docId) ? cosById.get(docId)! : null;
    const byFts = ftsIds.has(docId);
    if (gate && !byFts && (cos === null || cos < gate)) continue;
    out.push({
      path: row.path,
      layer: row.layer,
      status: row.status,
      title: row.title,
      created: row.created,
      score,
      cos,
      fts: byFts,
      doc_id: docId,
    });
  }
  out.sort((a, b) => b.score - a.score);
  return out.slice(0, k);
}

// --- kb-recall post-processing ------------------------------------------------

export function stemOf(p: string): string {
  const norm = p.replace(/\\/g, "/");
  const base = norm.slice(norm.lastIndexOf("/") + 1);
  const dot = base.lastIndexOf(".");
  return dot > 0 ? base.slice(0, dot) : base;
}

function splitFrontmatter(text: string): [string, string] {
  if (!text.startsWith("---")) return ["", text];
  const m = /^---\s*$/m.exec(text.slice(3));
  if (!m || m.index === undefined) return ["", text];
  const end = 3 + m.index;
  let fm = text.slice(3, end).replace(/^\n+/, "").replace(/\s+$/, "");
  let body = text.slice(end + m[0].length);
  if (body.startsWith("\n")) body = body.slice(1);
  return [fm, body];
}

function parseFrontmatter(text: string): Record<string, string> {
  const [fm] = splitFrontmatter(text);
  const data: Record<string, string> = {};
  if (!fm) return data;
  for (const line of fm.split(/\r?\n/)) {
    if (!line.trim() || line.trimStart().startsWith("#")) continue;
    const idx = line.indexOf(":");
    if (idx < 0) continue;
    const key = line.slice(0, idx).trim();
    let raw = line.slice(idx + 1).trim();
    if ((raw.startsWith('"') && raw.endsWith('"')) || (raw.startsWith("'") && raw.endsWith("'"))) {
      raw = raw.slice(1, -1);
    }
    data[key] = raw;
  }
  return data;
}

function readFrontmatter(path: string): Record<string, string> {
  try {
    return parseFrontmatter(readFileSync(path, "utf8"));
  } catch {
    return {};
  }
}

function readMemoryStatus(path: string): string {
  const fm = readFrontmatter(path);
  const status = fm.status ?? "";
  return MEMORY_STATUSES.has(status) ? status : "unverified";
}

function todayDate(): Date {
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate());
}

function ageDays(isoDate: string, today: Date): number {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(isoDate ?? ""));
  if (!m) return 0;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  if (Number.isNaN(d.getTime())) return 0;
  return Math.max(0, Math.round((today.getTime() - d.getTime()) / 86400000));
}

function recencyFactor(age: number, memoryType: string): number {
  if (age <= 0) return 1.0;
  const hl = HALF_LIFE_DAYS[memoryType] ?? DEFAULT_HALF_LIFE;
  return Math.max(RECENCY_FLOOR, 0.5 ** (age / hl));
}

function importanceFactor(value: string | undefined): number {
  let imp = 3;
  const parsed = Number.parseInt(String(value ?? ""), 10);
  if (Number.isFinite(parsed)) imp = parsed;
  imp = Math.min(5, Math.max(1, imp));
  return 1.0 + 0.05 * (imp - 3);
}

function trustFactor(evidence: string | undefined): number {
  const tier = TRUST_RANK[String(evidence ?? "")] ?? 1;
  return 1.0 + 0.05 * (tier - 1);
}

function usageFactor(lastUsedIso: string, today: Date): number {
  if (!lastUsedIso) return 1.0;
  const age = ageDays(lastUsedIso, today);
  if (age <= 30) return 1.10;
  if (age <= 90) return 1.05;
  return 1.0;
}

function noiseFactor(noise: number, injected: number): number {
  if (noise <= 0 || injected <= 0) return 1.0;
  return Math.max(0.8, 1.0 - 0.2 * Math.min(1.0, noise / injected));
}

function readUsageStats(usageDbPath: string, stems: string[]): Map<string, UsageStats> {
  const out = new Map<string, UsageStats>();
  if (!stems.length || !existsSync(usageDbPath)) return out;
  let db: Database | null = null;
  try {
    db = new Database(usageDbPath, { readonly: true });
    const placeholders = stems.map(() => "?").join(",");
    const rows = db.query(
      `SELECT stem, last_used, noise, injected FROM usage WHERE stem IN (${placeholders})`,
    ).all(...stems) as unknown as Array<{ stem: string; last_used: string | null; noise: number | null; injected: number | null }>;
    for (const r of rows) {
      out.set(r.stem, {
        last_used: r.last_used ?? "",
        noise: r.noise ?? 0,
        injected: r.injected ?? 0,
      });
    }
  } catch {
    return new Map();
  } finally {
    try { db?.close(); } catch { /* ignore */ }
  }
  return out;
}

export function rerankHits(hits: Hit[], usageDbPath: string, today = todayDate()): RecallHit[] {
  const stats = readUsageStats(usageDbPath, hits.map((h) => stemOf(h.path)));
  const out: RecallHit[] = [];
  for (const h of hits) {
    let score = h.score;
    if (h.layer === "memory") {
      const fm = readFrontmatter(h.path);
      const ref = fm.updated || fm.valid_from || fm.created || "";
      score = score
        * recencyFactor(ageDays(ref, today), fm.memory_type ?? "feit")
        * importanceFactor(fm.importance)
        * trustFactor(fm.evidence_basis);
    }
    const st = stats.get(stemOf(h.path));
    if (st) {
      score *= usageFactor(st.last_used, today);
      score *= noiseFactor(st.noise, st.injected);
    }
    out.push({ ...h, score, pre_rerank_score: h.score });
  }
  out.sort((a, b) => b.score - a.score);
  return out;
}

export interface RecallOptions {
  k?: number;
  minCos?: number;
  fusion?: string;
  today?: Date;
}

export function recallLayer(
  db: Database,
  schema: SchemaInfo,
  qvec: number[],
  queryText: string,
  layer: "wiki" | "memory",
  cfg: EmbedConfig,
  usageDbPath: string,
  opts: RecallOptions = {},
): RecallHit[] {
  const k = opts.k ?? (layer === "wiki" ? cfg.retrieve_top_n : cfg.memory_top_n);
  const minCos = opts.minCos ?? (layer === "wiki" ? cfg.retrieve_threshold : cfg.memory_threshold);
  const fusion = opts.fusion ?? (layer === "wiki" ? cfg.wiki_fusion : cfg.memory_fusion);
  let hits = searchLayer(db, schema, qvec, queryText, { layer, k, minCos, fusion });
  if (layer === "memory") {
    hits = hits.filter((h) => readMemoryStatus(h.path) === "current");
  }
  return rerankHits(hits, usageDbPath, opts.today ?? todayDate()).slice(0, k);
}

/** Combined wiki+memory recall for one query: both layers, never fused. */
export function recallBoth(
  db: Database,
  schema: SchemaInfo,
  qvec: number[],
  queryText: string,
  cfg: EmbedConfig,
  usageDbPath: string,
  opts: { kWiki?: number; kMemory?: number; today?: Date } = {},
): { wiki: RecallHit[]; memory: RecallHit[] } {
  return {
    wiki: recallLayer(db, schema, qvec, queryText, "wiki", cfg, usageDbPath, { k: opts.kWiki ?? cfg.retrieve_top_n, today: opts.today }),
    memory: recallLayer(db, schema, qvec, queryText, "memory", cfg, usageDbPath, { k: opts.kMemory ?? cfg.memory_top_n, today: opts.today }),
  };
}

// --- CLI ----------------------------------------------------------------------

interface CliArgs {
  db?: string;
  vault?: string;
  query?: string;
  k?: number;
  json?: boolean;
  evalSet?: string;
  out?: string;
}

function parseArgs(argv: string[]): CliArgs {
  const out: CliArgs = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const next = (): string => argv[++i] ?? "";
    if (a === "--db") out.db = next();
    else if (a === "--vault") out.vault = next();
    else if (a === "--query") out.query = next();
    else if (a === "--k") out.k = Number(next());
    else if (a === "--json") out.json = true;
    else if (a === "--eval-set") out.evalSet = next();
    else if (a === "--out") out.out = next();
  }
  return out;
}

async function main(): Promise<void> {
  const args = parseArgs(process.argv.slice(2));
  const vault = args.vault ?? process.env.KENNISBANK_VAULT ?? "";
  const dbPath = args.db ?? (vault ? join(vault, ".claude", "kb-index.db") : "");
  const cfg = loadConfig(vault);
  const opened = openIndex(dbPath);
  if (!opened.ok || !opened.db || !opened.schema) {
    const fail = { status: "unusable", code: opened.code, message: opened.message, hits: [] };
    console.log(args.json ? JSON.stringify(fail) : `${fail.code}: ${fail.message}`);
    process.exitCode = 0; // fail-open: unknown schema is a soft result, not a crash
    return;
  }
  const db = opened.db;
  try {
    if (args.evalSet) {
      // Batch mode for parity: the eval set is private vault data and is read
      // read-only; output stays a caller-chosen temp file, never in the repo.
      const set = JSON.parse(readFileSync(args.evalSet, "utf8")) as unknown;
      if (!Array.isArray(set)) throw new Error("eval set must be a JSON list");
      const results: Array<Record<string, unknown>> = [];
      for (const raw of set) {
        if (!raw || typeof raw !== "object") continue;
        const item = raw as { q?: unknown; expect?: unknown; type?: unknown };
        if (typeof item.q !== "string") continue;
        const qvec = await embedQuery(item.q, cfg);
        if (!qvec) { results.push({ ok: false, code: "embed_unavailable" }); continue; }
        const both = recallBoth(db, opened.schema, qvec, item.q, cfg, join(vault, ".claude", "kb-usage.db"),
          { kWiki: args.k ?? cfg.retrieve_top_n, kMemory: args.k ?? cfg.memory_top_n });
        results.push({
          ok: true,
          q: item.q,
          type: item.type ?? "",
          expect: item.expect ?? [],
          qvec,
          wiki: both.wiki,
          memory: both.memory,
        });
      }
      const payload = {
        schema: opened.schema,
        extension_path: opened.extension_path,
        embed_id: embedId(cfg),
        query_embed_id: queryEmbedId(cfg),
        results,
      };
      const text = JSON.stringify(payload);
      if (args.out) await Bun.write(args.out, text);
      else console.log(text);
      return;
    }
    const query = args.query ?? "";
    if (!query) {
      console.log("usage: bun recall.ts --db <copy.db> --vault <vault> --query <text> [--k 3] [--json]");
      process.exitCode = 2;
      return;
    }
    const qvec = await embedQuery(query, cfg);
    if (!qvec) {
      console.log(JSON.stringify({ status: "unusable", code: "embed_unavailable", hits: [] }));
      return;
    }
    const both = recallBoth(db, opened.schema, qvec, query, cfg, join(vault, ".claude", "kb-usage.db"), {
      kWiki: args.k ?? cfg.retrieve_top_n,
      kMemory: args.k ?? cfg.memory_top_n,
    });
    if (args.json) {
      console.log(JSON.stringify({
        status: both.wiki.length || both.memory.length ? "ok" : "no_hit",
        schema: opened.schema,
        extension_path: opened.extension_path,
        wiki: both.wiki,
        memory: both.memory,
      }));
    } else {
      console.log(`schema layout=${opened.schema.layout} dim=${opened.schema.dim}`);
      for (const layer of ["wiki", "memory"] as const) {
        console.log(`[${layer}]`);
        for (const h of both[layer]) {
          console.log(`  ${h.score.toFixed(4)} cos=${h.cos === null ? "-" : h.cos.toFixed(4)} ${stemOf(h.path)}`);
        }
      }
    }
  } finally {
    db.close();
  }
}

if (import.meta.main) {
  main().catch((e: unknown) => {
    // Fail-open: never crash a caller over an index/schema/embed problem.
    console.log(JSON.stringify({ status: "unusable", code: "search_error", message: errMessage(e), hits: [] }));
  });
}
