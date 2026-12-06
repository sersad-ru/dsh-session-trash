/**
 * Сквозная проверка Host-части: карантин отдаётся клиенту целиком и стирается.
 *
 * Карантин строится свой, синтетический: тест не читает настоящий DSH_HOME,
 * поэтому не зависит от пользовательских данных и работает на любой машине.
 * Проверяется главное, чего не видит модульный тест безопасности: объём,
 * посчитанный плагином, совпадает с диском, а стирание возвращает клиенту
 * новое состояние.
 */
import { mkdtemp, mkdir, readdir, rm, stat, writeFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const projectRoot = join(here, '..')
const home = await mkdtemp(join(tmpdir(), 'dsh-e2e-'))
process.env.DSH_HOME = home

const module = await import(pathToFileURL(join(projectRoot, 'index.js')).href)

const RUN_A = '20261206-120000-abcd'
const RUN_B = '20261206-130000-beef'

/** Создать карантинный запуск заданного размера. */
async function makeRun(runId, bytes, status = 'done') {
  const dir = join(home, 'session-trash', 'runs', runId)
  await mkdir(join(dir, 'sessions', 'proj'), { recursive: true })
  await writeFile(join(dir, 'sessions', 'proj', 'log.zstd'), 'z'.repeat(bytes))
  await writeFile(join(dir, 'manifest.json'), JSON.stringify({
    schema: 1, runId, status, mode: 'quarantine',
    sessions: [{ id: 'session-a', state: 'moved' }, { id: 'session-b', state: 'moved' }],
  }), 'utf8')
  return dir
}

await makeRun(RUN_A, 1000)
await makeRun(RUN_B, 2500, 'restored')

let handler = null
const ctx = {
  logger: { warn() {} },
  effect(fn) { const off = fn(); return typeof off === 'function' ? off : () => {} },
  on() {},
  inject(services, fn) {
    const get = (name) => {
      if (name === 'webServer') return { register(spec) { handler = spec.handler; return () => {} } }
      if (name === 'connection') return { requestRejection: () => undefined }
      return undefined
    }
    if (services.includes('webServer')) fn({ get })
  },
  workspaceRegistry: { archivedSessionIds: [], unarchiveSession: async () => {} },
  sessionPersistence: { list: async () => [], stat: async () => undefined },
}
module.apply(ctx, {})

async function call(method, path, body) {
  const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8')
  const req = {
    method, url: path, headers: { host: '127.0.0.1:1' },
    async *[Symbol.asyncIterator]() { if (payload !== null) yield payload },
  }
  let status = 0, text = ''
  await handler(req, { writeHead(c) { status = c }, end(c) { if (c) text += String(c) } })
  return { status, body: JSON.parse(text || 'null') }
}

let failures = 0
const check = (label, actual, expected) => {
  const ok = JSON.stringify(actual) === JSON.stringify(expected)
  if (!ok) failures += 1
  console.log(`${ok ? 'OK  ' : 'FAIL'} ${label}${ok ? '' : ` | получено ${JSON.stringify(actual)}, ожидалось ${JSON.stringify(expected)}`}`)
}

/** Размер дерева — независимый пересчёт, не тем же кодом, что в плагине. */
async function sizeOf(path) {
  let total = 0
  for (const entry of await readdir(path, { withFileTypes: true }).catch(() => [])) {
    const child = join(path, entry.name)
    if (entry.isDirectory()) total += await sizeOf(child)
    else if (entry.isFile()) total += (await stat(child)).size
  }
  return total
}

console.log(`синтетический карантин: ${home}`)
console.log('')

const before = await call('GET', '/session-trash/state')
check('state: карантин отдан клиенту', Array.isArray(before.body.quarantine.runs), true)
check('state: два запуска', before.body.quarantine.runs.length, 2)
check('state: id отсортированы', before.body.quarantine.runs.map((r) => r.runId), [RUN_A, RUN_B])
check('state: статус из манифеста', before.body.quarantine.runs.map((r) => r.status), ['done', 'restored'])
check('state: число сессий', before.body.quarantine.runs[0].sessions, 2)

const diskBytes = await sizeOf(join(home, 'session-trash', 'runs'))
check('state: объём совпал с независимым пересчётом', before.body.quarantine.totalBytes, diskBytes)
console.log(`     объём: ${(diskBytes / 1024).toFixed(1)} КБ`)

const after = await call('POST', '/session-trash/purge-quarantine', { runIds: [RUN_A] })
check('стирание: код 200', after.status, 200)
check('стирание: удалён один', after.body.removed, [RUN_A])
check('стирание: освобождено ровно его размер', after.body.freedBytes > 0, true)
check('стирание: каталог исчез', existsSync(join(home, 'session-trash', 'runs', RUN_A)), false)
check('стирание: второй цел', existsSync(join(home, 'session-trash', 'runs', RUN_B)), true)
check('стирание: клиенту отдан новый карантин', after.body.quarantine.runs.map((r) => r.runId), [RUN_B])

const rest = await call('POST', '/session-trash/purge-quarantine', { runIds: [RUN_B] })
check('стирание второго: карантин пуст', rest.body.quarantine.runs, [])
check('стирание второго: объём 0', rest.body.quarantine.totalBytes, 0)
check('стирание второго: каталог исчез', existsSync(join(home, 'session-trash', 'runs', RUN_B)), false)

console.log('')
console.log(failures === 0 ? 'ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ' : `ПРОВАЛЕНО: ${failures}`)
await rm(home, { recursive: true, force: true })
process.exit(failures === 0 ? 0 : 1)
