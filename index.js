/**
 * Host half of `dsh-session-trash`.
 *
 * The plugin only *marks* archived sessions for deletion and tells the user the
 * command that deletes them. It deletes nothing itself: removal happens outside
 * the running harness, through `scripts/dsh-session-prune.py`, while DSH is
 * closed. That split is deliberate — deleting a session's files under a live
 * DSH would have to reach into several internal caches (session persistence,
 * the projection cache, the workspace registry), and the harness offers no
 * supported way to do that.
 *
 * What this half owns:
 *   - `session-trash/marks.json` under the harness home (schema 1);
 *   - four HTTP routes under the configured prefix for the Client half;
 *   - dropping a mark when its session leaves the archive set;
 *   - a startup reconciliation against persistence and the registry.
 *
 * No dependency is imported from the harness: a bundle installed from a local
 * directory is linked, so its imports resolve against this workspace, where no
 * `@deepseek-ai/*` package exists. The row config is therefore read and
 * defaulted here rather than declared through a schema library.
 */

import { randomBytes } from 'node:crypto'
import { mkdir, readFile, readdir, rename, rm, stat, unlink, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** Marks file schema version this half writes and accepts. */
const MARKS_SCHEMA = 1

/** Largest accepted request body. */
const MAX_BODY_BYTES = 64 * 1024

/** Largest number of runs one purge request may erase. */
const MAX_PURGE_RUNS = 500

/**
 * Resolve the plugin row configuration, applying the documented defaults.
 * @param raw - the row's `config` object from the patch.
 * @returns the resolved settings.
 */
export function resolveConfig(raw) {
  const source = typeof raw === 'object' && raw !== null ? raw : {}
  return {
    strikeTitle: source.strikeTitle === undefined ? true : source.strikeTitle === true,
    webPrefix: typeof source.webPrefix === 'string' ? source.webPrefix : '/session-trash',
    healRegistry: source.healRegistry === undefined ? true : source.healRegistry === true,
  }
}

/**
 * The harness home, resolved as `@deepseek-ai/dsh-home-paths` resolves it: an
 * explicit `DSH_HOME` wins, a blank value counts as unset, `~/.dsh` is last.
 * @returns absolute harness home path.
 */
function dshHome() {
  const fromEnv = process.env.DSH_HOME
  if (typeof fromEnv === 'string' && fromEnv.trim() !== '') return fromEnv.trim()
  return join(homedir(), '.dsh')
}

/** Absolute path of the marks file. */
function marksPath() {
  return join(dshHome(), 'session-trash', 'marks.json')
}

/** Absolute path of the last-run report the script writes. */
function lastRunPath() {
  return join(dshHome(), 'session-trash', 'last-run.json')
}

/** Absolute path of the quarantine directory holding deleted-run copies. */
function runsPath() {
  return join(dshHome(), 'session-trash', 'runs')
}

/** A run id as the script writes it: `YYYYMMDD-HHMMSS-<4 hex>`. */
const RUN_ID = /^\d{8}-\d{6}-[0-9a-f]{4}$/

/**
 * Size of a directory tree in bytes, without following symbolic links.
 * Unreadable entries count as zero rather than failing the whole scan.
 * @param path - directory or file.
 * @returns total size in bytes.
 */
async function treeSize(path) {
  let total = 0
  let entries
  try {
    entries = await readdir(path, { withFileTypes: true })
  } catch {
    try {
      const info = await stat(path)
      return info.isFile() ? info.size : 0
    } catch {
      return 0
    }
  }
  for (const entry of entries) {
    const child = join(path, entry.name)
    if (entry.isDirectory()) total += await treeSize(child)
    else if (entry.isFile()) {
      try {
        total += (await stat(child)).size
      } catch {
        // Файл исчез между чтением каталога и обращением к нему.
      }
    }
  }
  return total
}

/**
 * Current quarantine contents: one entry per run, with its size.
 *
 * This is a read-only view for the settings page. Sizes come from the file
 * system, not from the manifests, so an interrupted run is counted too.
 * @returns `{ runs, totalBytes, unreadable }`.
 */
async function quarantineState() {
  const root = runsPath()
  let names
  try {
    names = await readdir(root, { withFileTypes: true })
  } catch {
    return { runs: [], totalBytes: 0, unreadable: false }
  }
  const runs = []
  let totalBytes = 0
  for (const entry of names) {
    if (!entry.isDirectory() || !RUN_ID.test(entry.name)) continue
    const bytes = await treeSize(join(root, entry.name))
    const manifest = await readJson(join(root, entry.name, 'manifest.json'))
    runs.push({
      runId: entry.name,
      bytes,
      status: typeof manifest?.status === 'string' ? manifest.status : 'unreadable',
      kind: typeof manifest?.kind === 'string' ? manifest.kind : 'delete',
      sessions: Array.isArray(manifest?.sessions) ? manifest.sessions.length : 0,
    })
    totalBytes += bytes
  }
  runs.sort((left, right) => left.runId.localeCompare(right.runId))
  return { runs, totalBytes, unreadable: false }
}

/**
 * Erase quarantine runs permanently.
 *
 * Quarantine lives in the plugin's own directory, which DSH neither reads nor
 * caches, so this needs no stopped harness — unlike deleting a session, which
 * rewrites logs, the projection cache and the registry.
 * @param runIds - exact run ids to erase; each is validated and confined.
 * @returns `{ removed, freedBytes, failed }`.
 */
async function purgeQuarantine(runIds) {
  const root = runsPath()
  const removed = []
  const failed = []
  let freedBytes = 0
  for (const runId of runIds) {
    // Идентификатор приходит от клиента: без проверки формы и удержания
    // внутри карантина `..` увёл бы удаление куда угодно.
    if (typeof runId !== 'string' || !RUN_ID.test(runId)) {
      failed.push({ runId: String(runId), reason: 'bad-id' })
      continue
    }
    const target = join(root, runId)
    const bytes = await treeSize(target)
    try {
      await rm(target, { recursive: true, force: false })
      removed.push(runId)
      freedBytes += bytes
    } catch (error) {
      failed.push({ runId, reason: error instanceof Error ? error.message : 'failed' })
    }
  }
  return { removed, freedBytes, failed }
}

/**
 * Absolute path of the prune script inside this installed package.
 * @returns absolute path, or undefined when the module URL has no file form.
 */
function scriptPath() {
  try {
    const here = dirname(fileURLToPath(import.meta.url))
    return join(here, 'scripts', 'dsh-session-prune.py')
  } catch {
    return undefined
  }
}

/** Read a JSON file, returning undefined when it is absent or unreadable. */
async function readJson(path) {
  try {
    return JSON.parse(await readFile(path, 'utf8'))
  } catch {
    return undefined
  }
}

/**
 * Write a JSON document atomically: a sibling temporary file plus `rename`.
 * @param path - destination file.
 * @param value - JSON-serializable document.
 */
async function writeJsonAtomic(path, value) {
  await mkdir(dirname(path), { recursive: true })
  const temporary = `${path}.${randomBytes(6).toString('hex')}.tmp`
  try {
    await writeFile(temporary, `${JSON.stringify(value, null, 2)}\n`, 'utf8')
    await rename(temporary, path)
  } catch (error) {
    await unlink(temporary).catch(() => undefined)
    throw error
  }
}

/**
 * Read one request body as JSON, bounded and never throwing on malformed input.
 * @param req - incoming request.
 * @returns the parsed body, or undefined when it is absent, oversized, or not JSON.
 */
async function readBody(req) {
  const chunks = []
  let size = 0
  for await (const chunk of req) {
    size += chunk.length
    if (size > MAX_BODY_BYTES) return undefined
    chunks.push(chunk)
  }
  if (size === 0) return {}
  try {
    const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    return typeof parsed === 'object' && parsed !== null ? parsed : undefined
  } catch {
    return undefined
  }
}

/** Send one JSON response. */
function sendJson(res, status, payload) {
  const body = Buffer.from(JSON.stringify(payload), 'utf8')
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': String(body.length),
    'cache-control': 'no-store',
  })
  res.end(body)
}
/** Whether the request's Origin matches its Host (absent Origin is allowed). */
function sameOrigin(req) {
  const origin = req.headers.origin
  if (typeof origin !== 'string' || origin === '') return true
  const host = String(req.headers.host ?? '')
  if (host === '') return true
  try {
    return new URL(origin).host === host
  } catch {
    return false
  }
}

/**
 * Store of marks, kept in memory and mirrored to `marks.json`.
 */
class MarksStore {
  /** @param ctx - plugin context, for diagnostics. */
  constructor(ctx) {
    this.ctx = ctx
    this.marks = {}
    this.loaded = false
  }

  /** Load the file once; an unknown schema refuses rather than guessing. */
  async load() {
    const document = await readJson(marksPath())
    if (document === undefined) {
      this.marks = {}
      this.loaded = true
      return this.marks
    }
    if (typeof document !== 'object' || document === null
      || document.schema !== MARKS_SCHEMA
      || typeof document.marks !== 'object' || document.marks === null) {
      throw new Error(`marks.json is not schema ${MARKS_SCHEMA}`)
    }
    this.marks = { ...document.marks }
    this.loaded = true
    return this.marks
  }

  /** Marks as the Client half reads them. */
  async snapshot() {
    if (!this.loaded) await this.load()
    return { ...this.marks }
  }

  /** Persist the current marks. */
  async flush() {
    await writeJsonAtomic(marksPath(), {
      schema: MARKS_SCHEMA,
      updatedAt: new Date().toISOString(),
      marks: this.marks,
    })
  }

  /**
   * Drop one mark, persisting only when something changed.
   * @param sessionId - session whose mark is removed.
   * @returns whether a mark was present.
   */
  async remove(sessionId) {
    if (!this.loaded) await this.load()
    if (!Object.hasOwn(this.marks, sessionId)) return false
    delete this.marks[sessionId]
    await this.flush()
    return true
  }
}

/** Plugin services. `webServer` is attached reactively: it may mount later. */
export const inject = ['workspaceRegistry', 'sessionPersistence']

/** @param ctx - plugin context. @param config - the row's configuration object. */
export function apply(ctx, config) {
  const settings = resolveConfig(config)
  const store = new MarksStore(ctx)

  /**
   * Descendant subagent sessions of one root: the whole chain downward, read
   * from stored headers. The script uses this when it cannot read compressed
   * logs itself.
   * @param rootId - root session id.
   * @returns descendant ids in breadth-first order.
   */
  async function descendantsOf(rootId) {
    const snapshots = await ctx.sessionPersistence.list()
    const childrenOf = new Map()
    for (const snapshot of snapshots) {
      const header = snapshot.header
      if (header.origin !== 'subagent' || header.parentSession === undefined) continue
      const bucket = childrenOf.get(header.parentSession)
      if (bucket === undefined) childrenOf.set(header.parentSession, [header.id])
      else bucket.push(header.id)
    }
    const out = []
    const seen = new Set([rootId])
    const queue = [rootId]
    while (queue.length > 0) {
      const current = queue.shift()
      for (const child of childrenOf.get(current) ?? []) {
        if (seen.has(child)) continue
        seen.add(child)
        out.push(child)
        queue.push(child)
      }
    }
    return out
  }

  /**
   * Mark one archived session for deletion.
   * @param sessionId - session to mark.
   * @param displayTitle - row title captured at marking time.
   * @returns the resulting marks.
   */
  async function mark(sessionId, displayTitle) {
    if (typeof sessionId !== 'string' || sessionId === '') {
      throw new Error('not-found')
    }
    const snapshot = await ctx.sessionPersistence.stat(sessionId)
    if (snapshot === undefined) throw new Error('not-found')
    if (snapshot.header.origin === 'subagent') throw new Error('subagent-child')
    if (!ctx.workspaceRegistry.archivedSessionIds.includes(sessionId)) {
      throw new Error('not-archived')
    }
    if (!store.loaded) await store.load()
    store.marks[sessionId] = {
      markedAt: new Date().toISOString(),
      title: typeof displayTitle === 'string' && displayTitle !== '' ? displayTitle : null,
      cwd: snapshot.header.cwd ?? null,
      sizeBytes: snapshot.sizeBytes ?? 0,
      descendants: await descendantsOf(sessionId),
    }
    await store.flush()
    return store.snapshot()
  }

  /** Remove one mark. */
  async function unmark(sessionId) {
    await store.remove(sessionId)
    return store.snapshot()
  }

  /** Remove every mark. */
  async function unmarkAll() {
    if (!store.loaded) await store.load()
    store.marks = {}
    await store.flush()
    return store.snapshot()
  }

  /** Everything the Client half needs to render. */
  async function state() {
    const script = scriptPath()
    return {
      marks: await store.snapshot(),
      lastRun: await readJson(lastRunPath()) ?? null,
      quarantine: await quarantineState(),
      scriptPath: script ?? null,
      command: script === undefined
        ? null
        : `python "${script}" delete --marked`,
      strikeTitle: settings.strikeTitle,
    }
  }

  // ── HTTP routes for the Client half ───────────────────────────────────────
  const prefix = String(settings.webPrefix ?? '').trim()
  if (prefix !== '' && !prefix.startsWith('/')) {
    ctx.logger.warn(`session-trash: webPrefix "${prefix}" is not an absolute path; routes stay off`)
  }
  if (prefix !== '' && prefix.startsWith('/')) {
    ctx.inject(['webServer'], (httpCtx) => {
      const webServer = httpCtx.get('webServer') ?? httpCtx.webServer
      if (webServer === undefined || typeof webServer.register !== 'function') return
      const handler = async (req, res) => {
        try {
          const connection = httpCtx.get('connection')
          if (typeof connection?.requestRejection === 'function') {
            const rejection = connection.requestRejection(req)
            if (rejection !== undefined) {
              return sendJson(res, rejection, { ok: false, error: 'unauthorized' })
            }
          }
          if (!sameOrigin(req)) return sendJson(res, 403, { ok: false, error: 'forbidden' })
          const url = new URL(String(req.url ?? '/'), 'http://localhost')
          const rest = url.pathname.startsWith(prefix)
            ? url.pathname.slice(prefix.length) || '/'
            : url.pathname
          const method = String(req.method ?? 'GET').toUpperCase()

          if (rest === '/state' && method === 'GET') {
            return sendJson(res, 200, { ok: true, ...(await state()) })
          }
          if (method === 'POST' && (rest === '/mark' || rest === '/unmark' || rest === '/unmark-all')) {
            const body = await readBody(req)
            if (body === undefined) return sendJson(res, 400, { ok: false, error: 'bad-request' })
            if (rest === '/mark') {
              const marks = await mark(body.sessionId, body.displayTitle)
              return sendJson(res, 200, { ok: true, marks })
            }
            if (rest === '/unmark') {
              if (typeof body.sessionId !== 'string') {
                return sendJson(res, 400, { ok: false, error: 'bad-request' })
              }
              return sendJson(res, 200, { ok: true, marks: await unmark(body.sessionId) })
            }
            return sendJson(res, 200, { ok: true, marks: await unmarkAll() })
          }
          if (method === 'POST' && rest === '/purge-quarantine') {
            const body = await readBody(req)
            if (body === undefined) return sendJson(res, 400, { ok: false, error: 'bad-request' })
            if (!Array.isArray(body.runIds) || body.runIds.length === 0) {
              return sendJson(res, 400, { ok: false, error: 'bad-request' })
            }
            if (body.runIds.length > MAX_PURGE_RUNS) {
              return sendJson(res, 400, { ok: false, error: 'too-many-runs' })
            }
            const result = await purgeQuarantine(body.runIds)
            return sendJson(res, 200, { ok: true, ...result, quarantine: await quarantineState() })
          }
          return sendJson(res, 404, { ok: false, error: 'not-found' })
        } catch (error) {
          ctx.logger.warn(`session-trash: route failed: ${String(error)}`)
          const reason = error instanceof Error ? error.message : 'failed'
          return sendJson(res, 200, { ok: false, error: reason })
        }
      }
      ctx.effect(
        () => webServer.register({ kind: 'prefix', path: prefix, handler }),
        'session-trash: routes',
      )
    })
  }

  // ── Unarchiving drops the mark ────────────────────────────────────────────
  // This listener must never reject: a rejection keeps the session archived.
  ctx.on('workspace/session-unarchiving', ({ sessionId }) => {
    void (async () => {
      try {
        await store.remove(sessionId)
      } catch (error) {
        ctx.logger.warn(`session-trash: could not drop the mark of '${sessionId}': ${String(error)}`)
      }
    })()
  })

  // ── Startup reconciliation ────────────────────────────────────────────────
  ctx.effect(() => {
    void (async () => {
      try {
        const marks = await store.snapshot()
        const archived = new Set(ctx.workspaceRegistry.archivedSessionIds)
        for (const sessionId of Object.keys(marks)) {
          let snapshot
          try {
            snapshot = await ctx.sessionPersistence.stat(sessionId)
          } catch (error) {
            ctx.logger.warn(`session-trash: stat('${sessionId}') failed: ${String(error)}`)
            continue
          }
          if (snapshot !== undefined && archived.has(sessionId)) continue
          await store.remove(sessionId)
        }
      } catch (error) {
        ctx.logger.warn(`session-trash: mark reconciliation failed: ${String(error)}`)
      }

      if (!settings.healRegistry) return
      try {
        const lastRun = await readJson(lastRunPath())
        const deleted = Array.isArray(lastRun?.deleted) ? lastRun.deleted : []
        if (deleted.length === 0) return
        for (const sessionId of deleted) {
          if (typeof sessionId !== 'string') continue
          if (!ctx.workspaceRegistry.archivedSessionIds.includes(sessionId)) continue
          if (await ctx.sessionPersistence.stat(sessionId) !== undefined) continue
          await ctx.workspaceRegistry.unarchiveSession(sessionId)
          ctx.logger.warn(`session-trash: dropped stale archive entry '${sessionId}'`)
        }
      } catch (error) {
        ctx.logger.warn(`session-trash: registry heal failed: ${String(error)}`)
      }
    })()
    return () => undefined
  }, 'session-trash: startup reconciliation')
}
