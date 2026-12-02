// Import & Update-Diff für bestehende .mrpack-Modpacks (EGM Proposal C)
import { pack } from "./pack.svelte";
import { fname } from "./export";
import packRules from "../../../config/pack-rules.json";

export interface MrpackExtraFile {
  path: string;
  hashes: Record<string, string>;
  downloads: string[];
  fileSize: number;
  env?: { client?: string; server?: string };
}

export interface MrpackUpdatedEntry {
  slug: string;
  name: string;
  fromVerOrFile: string;
  toVer: string;
  isLibraryOrCore?: boolean;
  quarantineReason?: string;
}

export interface MrpackImportReport {
  packName: string;
  mcVersion: string;
  totalFiles: number;
  matchedSelectableSlugs: string[];
  unchanged: string[];
  updated: MrpackUpdatedEntry[];
  libraries: string[];
  locked: string[];
  blocked: string[];
  extraFiles: MrpackExtraFile[];
  options?: {
    renderDistance?: number;
    simulationDistance?: number;
    maxFps?: number;
  };
}

function isSafeRelPath(p: string): string | null {
  const norm = String(p || "").replace(/\\/g, "/");
  if (!norm || norm.startsWith("/") || norm.split("/").some(seg => !seg || seg === "." || seg === "..")) {
    return null;
  }
  return norm;
}

function normStem(raw: string): string {
  let s = String(raw || "");
  try { s = decodeURIComponent(s); } catch {}
  s = s.split("/").pop() || s;
  s = s.replace(/\.(jar|zip)$/i, "");
  s = s.replace(/^[a-z0-9_-]+--/i, "");
  s = s.replace(/[-+_](?:mc)?v?\d+(?:\.[0-9xX]+)*(?:[-+._].*)?$/i, "");
  s = s.replace(/[-+_](?:fabric|quilt|forge|neoforge)$/i, "");
  s = s.toLowerCase().replace(/[^a-z0-9]/g, "");
  return s;
}

function extractMrProjectId(url: string): string | null {
  const m = String(url || "").match(/cdn\.modrinth\.com\/data\/([A-Za-z0-9]+)\//);
  return m ? m[1] : null;
}

function dirPtHint(pathStr: string): "m" | "r" | "s" | "d" | null {
  const p = String(pathStr || "").replace(/\\/g, "/");
  if (p.startsWith("resourcepacks/")) return "r";
  if (p.startsWith("shaderpacks/")) return "s";
  if (p.startsWith("datapacks/") || p.startsWith("global_packs/") || p.startsWith("config/paxi/")) return "d";
  if (p.startsWith("mods/")) return "m";
  return null;
}

export async function importMrpackFile(file: File): Promise<MrpackImportReport> {
  const { default: JSZip } = await import("jszip");
  let zip: Awaited<ReturnType<typeof JSZip.loadAsync>>;
  try {
    zip = await JSZip.loadAsync(await file.arrayBuffer());
  } catch {
    throw new Error("Die Datei konnte nicht als ZIP/.mrpack gelesen werden.");
  }

  const idxEntry = zip.file("modrinth.index.json");
  if (!idxEntry) {
    throw new Error("Keine gültige .mrpack-Datei: modrinth.index.json fehlt.");
  }

  let idx: any;
  try {
    idx = JSON.parse(await idxEntry.async("string"));
  } catch {
    throw new Error("modrinth.index.json enthält kein gültiges JSON.");
  }

  if (!idx || idx.formatVersion !== 1 || idx.game !== "minecraft" || !Array.isArray(idx.files)) {
    throw new Error("Nicht unterstütztes .mrpack-Format (erwartet formatVersion 1 für Minecraft).");
  }

  let options: MrpackImportReport["options"];
  const optFile = zip.file("overrides/options.txt") || zip.file("overrides/config/defaultoptions/options.txt");
  if (optFile) {
    const txt = await optFile.async("string");
    const parsed: NonNullable<MrpackImportReport["options"]> = {};
    for (const line of txt.split(/\r?\n/)) {
      const colon = line.indexOf(":");
      if (colon < 0) continue;
      const k = line.slice(0, colon).trim();
      const v = line.slice(colon + 1).trim();
      if (!/^\d+$/.test(v)) continue;
      const num = Number(v);
      if (k === "renderDistance" && num >= 2 && num <= 64) parsed.renderDistance = num;
      else if (k === "simulationDistance" && num >= 2 && num <= 64) parsed.simulationDistance = num;
      else if (k === "maxFps" && num >= 10 && num <= 260) parsed.maxFps = num;
    }
    if (Object.keys(parsed).length) options = parsed;
  }

  const bySha1 = new Map<string, string>();
  const byMrId = new Map<string, string>();
  const byFn = new Map<string, string>();
  const byStem = new Map<string, string[]>();
  const addStem = (st: string, slug: string) => {
    if (st.length < 3) return;
    const arr = byStem.get(st);
    if (!arr) byStem.set(st, [slug]);
    else if (!arr.includes(slug)) arr.push(slug);
  };

  const jarRules = pack.data.jar_rules || {};
  for (const [slug, f] of Object.entries(pack.data.files)) {
    const sha1 = String(f[2] || "").toLowerCase();
    if (sha1) bySha1.set(sha1, slug);
    const mrId = extractMrProjectId(String(f[0] || ""));
    if (mrId && !byMrId.has(mrId)) byMrId.set(mrId, slug);
    const expFn = fname(slug).toLowerCase();
    if (!byFn.has(expFn)) byFn.set(expFn, slug);
    let rawFn = String(f[1] || "");
    try { rawFn = decodeURIComponent(rawFn); } catch {}
    if (rawFn && !byFn.has(rawFn.toLowerCase())) byFn.set(rawFn.toLowerCase(), slug);
    addStem(normStem(rawFn), slug);
    addStem(normStem(slug), slug);
    if (jarRules[slug]?.id) addStem(normStem(jarRules[slug].id), slug);
  }

  // Auch geblockte Katalogeinträge (die evtl. noch in files stehen), Mod-ID-Aliase oder reine Slug-Matches prüfen
  for (const slug of pack.BLOCKED.keys()) {
    addStem(normStem(slug), slug);
  }
  for (const [alias, slug] of Object.entries(packRules.knownModIdAliases || {})) {
    if (pack.data.files[slug]) addStem(normStem(alias), slug);
  }

  const selectableSet = new Set<string>();
  const unchangedSet = new Set<string>();
  const updatedMap = new Map<string, MrpackUpdatedEntry>();
  const librarySet = new Set<string>();
  const lockedSet = new Set<string>();
  const blockedSet = new Set<string>();
  const extraFiles: MrpackExtraFile[] = [];

  const qSha1s = pack.data.quarantine_sha1s || {};

  for (const entry of idx.files) {
    if (!entry || typeof entry.path !== "string") continue;
    const sha1 = String(entry.hashes?.sha1 || "").toLowerCase();
    let matchedSlug: string | null = null;
    let exactSha = false;

    if (sha1 && bySha1.has(sha1)) {
      matchedSlug = bySha1.get(sha1)!;
      exactSha = true;
    } else if (sha1 && qSha1s[sha1] && pack.data.files[qSha1s[sha1].slug]) {
      matchedSlug = qSha1s[sha1].slug;
    }

    if (!matchedSlug && Array.isArray(entry.downloads)) {
      for (const u of entry.downloads) {
        const mrId = extractMrProjectId(String(u));
        if (mrId && byMrId.has(mrId)) {
          matchedSlug = byMrId.get(mrId)!;
          break;
        }
      }
    }

    const baseRaw = entry.path.replace(/\\/g, "/").split("/").pop() || entry.path;
    let baseDec = baseRaw;
    try { baseDec = decodeURIComponent(baseRaw); } catch {}

    if (!matchedSlug) {
      const fnLow = baseDec.toLowerCase();
      if (byFn.has(fnLow)) matchedSlug = byFn.get(fnLow)!;
    }

    if (!matchedSlug) {
      const stem = normStem(baseDec);
      const candidates = byStem.get(stem) || [];
      const ptHint = dirPtHint(entry.path);
      const filtered = ptHint ? candidates.filter(c => pack.typ(c) === ptHint) : candidates;
      if (filtered.length === 1) matchedSlug = filtered[0];
      else if (candidates.length === 1) matchedSlug = candidates[0];
    }

    if (matchedSlug) {
      if (pack.BLOCKED.has(matchedSlug)) {
        blockedSet.add(matchedSlug);
        continue;
      }
      const isLibraryOrCore = pack.LOCKED.has(matchedSlug) || !pack.BY[matchedSlug];
      if (pack.LOCKED.has(matchedSlug)) {
        lockedSet.add(matchedSlug);
      } else if (!pack.BY[matchedSlug]) {
        librarySet.add(matchedSlug);
      } else {
        selectableSet.add(matchedSlug);
      }
      const curSha = String(pack.data.files[matchedSlug]?.[2] || "").toLowerCase();
      const sameSha = exactSha || (!!sha1 && !!curSha && sha1 === curSha);
      if (sameSha) {
        if (!isLibraryOrCore) unchangedSet.add(matchedSlug);
      } else if ((!isLibraryOrCore || (sha1 && curSha && sha1 !== curSha)) && !updatedMap.has(matchedSlug)) {
        updatedMap.set(matchedSlug, {
          slug: matchedSlug,
          name: pack.name(matchedSlug),
          fromVerOrFile: baseDec,
          toVer: String(pack.data.files[matchedSlug]?.[6] || fname(matchedSlug)),
          ...(isLibraryOrCore ? { isLibraryOrCore: true } : {}),
          ...(sha1 && qSha1s[sha1]?.reason ? { quarantineReason: qSha1s[sha1].reason } : {}),
        });
      }
      continue;
    }

    const safePath = isSafeRelPath(entry.path);
    const httpsDownloads = (Array.isArray(entry.downloads) ? entry.downloads : []).filter(
      (u: unknown): u is string => typeof u === "string" && u.startsWith("https://")
    );
    const sha512 = String(entry.hashes?.sha512 || "");
    const fileSize = Number(entry.fileSize || 0);
    if (safePath && httpsDownloads.length > 0 && /^[0-9a-f]{40}$/i.test(sha1) && /^[0-9a-f]{128}$/i.test(sha512) && fileSize > 0) {
      extraFiles.push({
        path: safePath,
        hashes: { sha1, sha512 },
        downloads: httpsDownloads,
        fileSize,
        env: entry.env && typeof entry.env === "object" ? {
          client: typeof entry.env.client === "string" ? entry.env.client : "required",
          server: typeof entry.env.server === "string" ? entry.env.server : "optional",
        } : undefined,
      });
    }
  }

  const packName = String(idx.name || file.name.replace(/\.(mrpack|zip)$/i, "") || "Importiertes Pack");
  const mcVersion = String(idx.dependencies?.minecraft || "");

  return {
    packName,
    mcVersion,
    totalFiles: idx.files.length,
    matchedSelectableSlugs: [...selectableSet],
    unchanged: [...unchangedSet],
    updated: [...updatedMap.values()],
    libraries: [...librarySet],
    locked: [...lockedSet],
    blocked: [...blockedSet],
    extraFiles,
    options,
  };
}
