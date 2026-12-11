/** Local, offline protocol bridge. No package installation happens here. */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { syncBuiltinESMExports } from 'node:module';
import http from 'node:http';
import https from 'node:https';
import http2 from 'node:http2';
import net from 'node:net';
import tls from 'node:tls';
import dns from 'node:dns';
import dgram from 'node:dgram';
import childProcess from 'node:child_process';
import workerThreads from 'node:worker_threads';

export const RENDERER_VERSION = '@grida/refig@0.0.7';
const MAX_ASSETS = 12;
const MAX_ASSET_BYTES = 64 * 1024 * 1024;
let guardInstalled = false;
let blockedOperations = 0;

/** Install before dynamic import: covers Node transports and common escapes.
 * This is a guard for the pinned renderer, not an OS sandbox for hostile code.
 */
export function installOfflineGuard() {
  if (guardInstalled) return;
  guardInstalled = true;
  function deny() {
    blockedOperations += 1;
    const error = new Error('Network and process creation are disabled during local Figma analysis.');
    error.code = 'OFFLINE_NETWORK_BLOCKED';
    throw error;
  }
  function replace(target, names) {
    for (const name of names) if (name in target) {
      Object.defineProperty(target, name, { value: deny, configurable: false, writable: false });
    }
  }
  Object.defineProperty(globalThis, 'fetch', {
    value: async () => deny(), configurable: false, writable: false,
  });
  for (const name of ['WebSocket', 'EventSource', 'XMLHttpRequest', 'WebTransport']) {
    Object.defineProperty(globalThis, name, { value: deny, configurable: false, writable: false });
  }
  replace(http, ['request', 'get']);
  replace(https, ['request', 'get']);
  replace(http.Agent.prototype, ['createConnection']);
  replace(https.Agent.prototype, ['createConnection']);
  replace(http2, ['connect']);
  replace(net, ['connect', 'createConnection']);
  replace(net.Socket.prototype, ['connect']);
  replace(tls, ['connect']);
  replace(dgram, ['createSocket']);
  replace(dgram.Socket.prototype, ['connect', 'send']);
  const dnsMethods = [...new Set([dns, dns.promises, dns.Resolver.prototype,
    dns.promises.Resolver.prototype].flatMap(target => Object.getOwnPropertyNames(target)
    .filter(name => /^(?:lookup|resolve|reverse)/.test(name) && typeof target[name] === 'function')))];
  replace(dns, dnsMethods);
  replace(dns.promises, dnsMethods);
  replace(dns.Resolver.prototype, dnsMethods);
  replace(dns.promises.Resolver.prototype, dnsMethods);
  replace(childProcess, ['exec', 'execSync', 'execFile', 'execFileSync', 'spawn', 'spawnSync', 'fork']);
  replace(workerThreads, ['Worker']);
  if (globalThis.navigator && 'sendBeacon' in globalThis.navigator) {
    Object.defineProperty(globalThis.navigator, 'sendBeacon', { value: deny });
  }
  // Named ESM imports of builtins must see the patched methods as well.
  syncBuiltinESMExports();
}

class AdapterError extends Error {
  constructor(code) { super(code); this.code = code; }
}

const PERSON_KEYS = new Set([
  'user', 'users', 'author', 'authors', 'authorname', 'username', 'fullname',
  'email', 'emailaddress', 'avatar', 'avatarurl', 'imgurl', 'owner', 'owners',
  'creator', 'createdby', 'modifiedby', 'lastmodifiedby', 'lasteditedby', 'editor',
  'editors', 'collaborator', 'collaborators', 'contributor', 'contributors',
  'member', 'members', 'permissions', 'comments', 'comment', 'clientmeta',
  'plugindata', 'sharedplugindata',
]);

function safeMetadata(value) {
  if (Array.isArray(value)) return value.map(safeMetadata);
  if (!value || typeof value !== 'object') return value;
  const result = Object.create(null);
  for (const [key, item] of Object.entries(value)) {
    if (!PERSON_KEYS.has(key.replace(/[_-]/g, '').toLowerCase())) result[key] = safeMetadata(item);
  }
  return result;
}

function normalizeRest(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new AdapterError('INVALID_JSON');
  let root = raw.document ?? (typeof raw.type === 'string' ? raw : null);
  if (!root && raw.nodes && typeof raw.nodes === 'object') {
    const roots = Object.values(raw.nodes).map(item => item?.document).filter(Boolean);
    if (roots.length) root = { id: '0:0', type: 'DOCUMENT', children: roots };
  }
  if (!root || typeof root !== 'object' || typeof root.type !== 'string') {
    throw new AdapterError('INVALID_JSON');
  }
  if (root.type !== 'DOCUMENT') root = { id: '0:0', type: 'DOCUMENT', children: [root] };
  if (!Array.isArray(root.children)) throw new AdapterError('INVALID_JSON');
  const children = root.children.map((node, index) => {
    if (!node || typeof node !== 'object' || typeof node.type !== 'string') {
      throw new AdapterError('INVALID_JSON');
    }
    return node.type === 'CANVAS' ? node : {
      id: `local-page-${index}`, name: 'Page', type: 'CANVAS', children: [node],
    };
  });
  // Include only design metadata. User objects/comments never enter the result.
  const result = { document: safeMetadata({ ...root, children }) };
  for (const key of ['components', 'componentSets', 'styles']) {
    if (raw[key] && typeof raw[key] === 'object') result[key] = safeMetadata(raw[key]);
  }
  return result;
}

function nativeRest(doc, warnings) {
  try {
    // In pinned 0.0.7 this triggers the lazy Kiwi parser and fills _figFile.
    // Font discovery also converts pages; a conversion error must not discard
    // an already decoded tree or prevent rendering another supported page.
    doc.listFontFamilies();
  } catch {
    if (!doc._figFile) throw new AdapterError('FIG_PARSE');
    warnings.push('Some native page features could not be converted during font discovery.');
  }
  const pages = doc._figFile?.pages;
  if (!Array.isArray(pages)) throw new AdapterError('FIG_PARSE');
  if (!pages.length) throw new AdapterError('NO_PAGES');
  const ordered = [...pages].sort((a, b) => a.sortkey < b.sortkey ? -1 : a.sortkey > b.sortkey ? 1 : 0);
  const children = ordered.map((page, index) => {
    const guid = page.canvas?.guid;
    return {
      id: guid ? `${guid.sessionID}:${guid.localID}` : `local-page-${index}`,
      name: page.name ?? 'Page', type: 'CANVAS', children: page.rootNodes ?? [],
    };
  });
  return { document: safeMetadata({ id: '0:0', name: 'Document', type: 'DOCUMENT', children }) };
}

/** Outermost visible frames/instances are screens. Sections are containers. */
export function selectScreens(envelope, nodeIds = null) {
  const candidates = [];
  const seen = new Set();
  function walk(node) {
    if (!node || typeof node !== 'object' || node.visible === false) return;
    if (['COMPONENT', 'COMPONENT_SET'].includes(node.type)) return;
    if (['FRAME', 'INSTANCE'].includes(node.type)) {
      if (typeof node.id === 'string' && !seen.has(node.id)) {
        seen.add(node.id);
        candidates.push(node);
      }
      return;
    }
    for (const child of node.children ?? []) walk(child);
  }
  walk(envelope.document);
  if (nodeIds === null) return { candidates, rejected: 0 };
  const byId = new Map(candidates.map(node => [node.id, node]));
  const requested = [...new Set(nodeIds.map(id => id.trim()))];
  return { candidates: requested.filter(id => byId.has(id)).map(id => byId.get(id)),
    rejected: requested.filter(id => !byId.has(id)).length };
}

function walkVisible(node, visit) {
  if (!node || typeof node !== 'object' || node.visible === false) return;
  visit(node);
  for (const child of node.children ?? []) walkVisible(child, visit);
}

function* imageRefs(node) {
  if (!node || typeof node !== 'object' || node.visible === false) return;
  const paints = [node.fills, node.strokes, node.background,
    ...Object.values(node.styleOverrideTable ?? {}).map(style => style?.fills)];
  for (const entries of paints) {
    if (!Array.isArray(entries)) continue;
    for (const paint of entries) {
      if (paint?.type === 'IMAGE' && paint.visible !== false) {
        yield typeof paint.imageRef === 'string' && paint.imageRef.trim() ? paint.imageRef : null;
      }
    }
  }
  for (const child of node.children ?? []) yield* imageRefs(child);
}

/** Copy originals only for successful screen renders; never decode or resize.
 * Resource lookup is lazy, so reaching the cap does not enumerate the archive.
 */
export function exportAssets(screens, resource, outputDir, warnings) {
  const assets = [];
  const seen = new Set();
  let oversized = false;
  for (const screen of screens) {
    for (const ref of imageRefs(screen)) {
      if (!ref || seen.has(ref)) continue;
      if (assets.length === MAX_ASSETS) {
        warnings.push(`Original image asset coverage is limited to ${MAX_ASSETS} assets.`);
        return assets;
      }
      const bytes = resource(ref);
      if (!(bytes instanceof Uint8Array) || !bytes.byteLength) continue;
      if (bytes.byteLength > MAX_ASSET_BYTES) {
        if (!oversized) warnings.push('Original image assets larger than 64 MiB were not exported.');
        oversized = true;
        continue;
      }
      const digest = createHash('sha256').update(ref).digest('hex');
      const outputPath = path.resolve(outputDir, `asset-${digest}.bin`);
      try {
        // Do not follow an existing destination symlink in a reused output dir.
        fs.writeFileSync(outputPath, bytes, { flag: fs.constants.O_WRONLY | fs.constants.O_CREAT
          | fs.constants.O_TRUNC | fs.constants.O_NOFOLLOW });
      } catch { throw new AdapterError('OUTPUT_WRITE'); }
      seen.add(ref);
      assets.push({ image_ref: ref, path: outputPath });
    }
  }
  return assets;
}

function localImages(directory, needed, warnings) {
  const images = Object.create(null);
  if (!fs.existsSync(directory)) return images;
  let oversized = false;
  try {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      if (!entry.isFile()) continue;
      const ref = entry.name.replace(/\.[^.]+$/, '');
      // Some archives use extensionless hashes.
      const key = needed.has(entry.name) ? entry.name : ref;
      if (needed.has(key)) {
        const location = path.join(directory, entry.name);
        if (fs.statSync(location).size > MAX_ASSET_BYTES) {
          if (!oversized) warnings.push('Some local image assets could not be read: assets larger than 64 MiB were skipped.');
          oversized = true;
          continue;
        }
        images[key] = fs.readFileSync(location);
      }
    }
  } catch {
    warnings.push('Some local image assets could not be read; affected screens may be incomplete.');
  }
  return images;
}

function localFonts(directory, families, warnings) {
  const fonts = Object.create(null);
  if (!fs.existsSync(directory)) return fonts;
  function scan(current) {
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const location = path.join(current, entry.name);
      if (entry.isDirectory()) scan(location);
      else if (entry.isFile() && /\.(ttf|otf|ttc)$/i.test(entry.name)) {
        // Family.ext or Family/{Regular,Bold,...}.ext; no OS font discovery.
        const stem = path.basename(entry.name, path.extname(entry.name));
        const parent = path.basename(current);
        const family = families.find(name => name.toLowerCase() === stem.toLowerCase())
          ?? families.find(name => name.toLowerCase() === parent.toLowerCase());
        if (family) (fonts[family] ??= []).push(new Uint8Array(fs.readFileSync(location)));
      }
    }
  }
  try { scan(directory); }
  catch { warnings.push('Some local font assets could not be read; embedded fallback fonts may be used.'); }
  return fonts;
}

function dimensions(node) {
  const box = node.absoluteRenderBounds ?? node.absoluteBoundingBox;
  let width = Number(box?.width);
  let height = Number(box?.height);
  if (!(width > 0 && Number.isFinite(width))) width = 1024;
  if (!(height > 0 && Number.isFinite(height))) height = 1024;
  // Keep pixels for local detail crops, with bounded WASM memory use.
  const factor = Math.min(1, 4096 / Math.max(width, height), Math.sqrt(8388608 / (width * height)));
  const outputWidth = Math.max(1, Math.floor(width * factor));
  const outputHeight = Math.max(1, Math.floor(height * factor));
  // In refig 0.0.7 width/height size the canvas, while PNG export uses the
  // node's own bounds. The explicit scale is needed to cap the actual PNG.
  return { width: outputWidth, height: outputHeight,
    scale: Math.min(factor, outputWidth / width, outputHeight / height) };
}

async function analyze(request) {
  const { input_path: inputPath, output_dir: outputDir, max_screens: maxScreens, node_ids: nodeIds } = request;
  if (typeof inputPath !== 'string' || typeof outputDir !== 'string'
      || !Number.isSafeInteger(maxScreens) || maxScreens < 0
      || (nodeIds !== null && (!Array.isArray(nodeIds) || nodeIds.some(id => typeof id !== 'string' || !id.trim())))) {
    throw new AdapterError('INVALID_REQUEST');
  }
  if (Number(process.versions.node.split('.')[0]) < 22) throw new AdapterError('UNSUPPORTED_NODE');
  // Every dependency is imported only after installing the transport guard.
  let FigmaDocument, FigmaRenderer;
  try { ({ FigmaDocument, FigmaRenderer } = await import('@grida/refig')); }
  catch { throw new AdapterError('SETUP'); }
  const warnings = [];
  let doc, document;
  const native = path.extname(inputPath).toLowerCase() === '.fig';
  try {
    if (native) {
      doc = FigmaDocument.fromFile(inputPath);
      document = nativeRest(doc, warnings);
    } else {
      document = normalizeRest(JSON.parse(fs.readFileSync(inputPath, 'utf8').replace(/^\uFEFF/, '')));
      doc = new FigmaDocument(document);
    }
  } catch (error) {
    if (error instanceof AdapterError) throw error;
    if (error?.code === 'ENOENT' || error?.code === 'EACCES') throw new AdapterError('INPUT_READ');
    throw new AdapterError(native ? 'FIG_PARSE' : 'INVALID_JSON');
  }
  if (native) warnings.push(
    'Native .fig decoding uses an experimental third-party parser; unsupported features can differ from Figma.',
  );
  const selection = selectScreens(document, nodeIds);
  if (selection.rejected) warnings.push(`${selection.rejected} requested nodes are not eligible outermost visible FRAME/INSTANCE screens.`);
  const candidates = selection.candidates;
  if (!candidates.length) warnings.push('No eligible outermost visible FRAME/INSTANCE screens were found.');
  if (candidates.length > maxScreens) {
    warnings.push(`Screen coverage is limited to ${maxScreens} of ${candidates.length} eligible screens.`);
  }
  const images = [];
  if (maxScreens === 0 || !candidates.length) {
    return { document, images, assets: [], warnings, renderer_version: RENDERER_VERSION };
  }
  const allFamilies = new Set();
  for (const node of candidates) {
    walkVisible(node, item => {
      if (item.type === 'TEXT') {
        if (item.style?.fontFamily) allFamilies.add(item.style.fontFamily);
        for (const style of Object.values(item.styleOverrideTable ?? {})) {
          if (style?.fontFamily) allFamilies.add(style.fontFamily);
        }
      }
    });
  }
  const resources = Object.create(null);
  const resource = ref => native ? doc._figFile?.zip_files?.[`images/${ref}`] : resources[ref];
  const fonts = localFonts(path.join(path.dirname(inputPath), 'fonts'), [...allFamilies], warnings);
  const missingFonts = [...allFamilies].filter(family => !fonts[family] && !['Geist', 'Geist Mono'].includes(family));
  if (missingFonts.length) warnings.push(
    `${missingFonts.length} font families have no local font files; embedded fallback fonts may change text layout. Default font downloads are disabled.`,
  );
  try { fs.mkdirSync(outputDir, { recursive: true }); }
  catch { throw new AdapterError('OUTPUT_WRITE'); }
  let failed = 0;
  let incomplete = 0;
  const renderedScreens = [];
  const before = blockedOperations;
  let ordered = candidates;
  if (maxScreens > 1 && candidates.length > maxScreens) {
    const indices = new Set(Array.from({ length: maxScreens }, (_, i) =>
      Math.floor(i * (candidates.length - 1) / (maxScreens - 1))));
    // Sample across the file, with remaining candidates as fallbacks after a render failure.
    ordered = [...indices].map(index => candidates[index])
      .concat(candidates.filter((_, index) => !indices.has(index)));
  }
  for (const node of ordered) {
    if (images.length >= maxScreens) break;
    const refs = new Set(imageRefs(node));
    if (!native) {
      const needed = new Set([...refs].filter(ref => ref && !resources[ref]));
      if (needed.size) Object.assign(resources,
        localImages(path.join(path.dirname(inputPath), 'images'), needed, warnings));
    }
    const missing = [...refs].filter(ref => !ref || !resource(ref));
    let renderer;
    try {
      renderer = new FigmaRenderer(doc, { loadFigmaDefaultFonts: false, useEmbeddedFonts: true,
        images: native ? undefined : resources, fonts });
      const size = dimensions(node);
      const result = await renderer.render(node.id, { format: 'png', ...size });
      const bytes = Buffer.from(result.data);
      if (bytes.length < 24 || !bytes.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))) {
        throw new AdapterError('RENDER_FAILED');
      }
      const digest = createHash('sha256').update(node.id).digest('hex').slice(0, 24);
      const outputPath = path.resolve(outputDir, `screen-${digest}.png`);
      fs.writeFileSync(outputPath, bytes);
      images.push({ node_id: node.id, path: outputPath });
      renderedScreens.push(node);
      if (missing.length) incomplete += 1;
    } catch (error) {
      if (error?.code === 'ENOSPC' || error?.code === 'EACCES') throw new AdapterError('OUTPUT_WRITE');
      failed += 1;
    } finally {
      try { renderer?.dispose(); } catch { /* Do not leak vendor diagnostics. */ }
    }
  }
  if (incomplete) warnings.push(
    `${incomplete} rendered screens are incomplete: IMAGE fills lack local image assets. These are partial previews, not full renders.`,
  );
  if (failed) warnings.push(`${failed} eligible screens could not be rendered; screen coverage is incomplete.`);
  if (blockedOperations > before) warnings.push(
    'The offline guard blocked renderer network or process operations; no requests were sent.',
  );
  const assets = exportAssets(renderedScreens, resource, outputDir, warnings);
  return { document, images, assets, warnings, renderer_version: RENDERER_VERSION };
}

async function main() {
  installOfflineGuard();
  // Drop vendor console messages and WASM diagnostics. Results use a separate
  // JSON file, so library stdout can never be mistaken for model/report data.
  for (const method of ['log', 'info', 'warn', 'error', 'debug']) console[method] = () => {};
  let request;
  try {
    request = JSON.parse(fs.readFileSync(0, 'utf8'));
    if (typeof request.result_path !== 'string') throw new AdapterError('INVALID_REQUEST');
    const result = await analyze(request);
    fs.writeFileSync(request.result_path, JSON.stringify(result), 'utf8');
  } catch (error) {
    if (request && typeof request.result_path === 'string') {
      const code = error instanceof AdapterError ? error.code
        : error?.code === 'OFFLINE_NETWORK_BLOCKED' ? error.code : 'RENDER_FAILED';
      try { fs.writeFileSync(request.result_path, JSON.stringify({ error: { code } }), 'utf8'); } catch { /* No logs. */ }
    }
    process.exitCode = 1;
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
