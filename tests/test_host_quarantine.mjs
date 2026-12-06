/**
 * Проверка Host-части плагина без DSH.
 *
 * Главное здесь — безопасность стирания карантина: идентификаторы запусков
 * приходят от клиента, поэтому проверяется форма id и удержание цели внутри
 * каталога карантина. `..`, абсолютный путь, ссылка на чужой каталог и
 * посторонний id обязаны быть отвергнуты, а не стереть что-то ещё.
 */
import { mkdtemp, mkdir, readFile, rm, writeFile, readdir, symlink } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const projectRoot = join(here, '..')

/**
 * Временный каталог на томе, который поддерживает ссылки (junction).
 *
 * Это нужно для одной проверки: перенаправление карантинного запуска ссылкой
 * наружу не должно давать стереть чужой каталог. `tmpdir()` может лежать на
 * томе без поддержки ссылок, поэтому кандидаты перебираются по порядку.
 * @returns абсолютный путь пустого каталога.
 */
async function makeHome() {
  const candidates = [
    process.env.DSH_TEST_TMP,
    join(projectRoot, 'tests', '.tmp'),
    tmpdir(),
  ].filter((value) => typeof value === 'string' && value !== '')
  for (const base of candidates) {
    let candidate
    try {
      await mkdir(base, { recursive: true })
      candidate = await mkdtemp(join(base, 'dsh-host-test-'))
    } catch {
      continue
    }
    const probe = join(candidate, '.link-probe')
    try {
      await symlink(candidate, probe, 'junction')
      await rm(probe, { recursive: true, force: true })
      return candidate
    } catch {
      await rm(candidate, { recursive: true, force: true })
    }
  }
  // Ни один том ссылок не умеет: проверка ссылки будет пропущена явно.
  return mkdtemp(join(tmpdir(), 'dsh-host-test-'))
}

// DSH_HOME подменяется до импорта модуля: путь вычисляется при первом обращении.
const home = await makeHome()
process.env.DSH_HOME = home

const module = await import(pathToFileURL(join(projectRoot, 'index.js')).href)

let failures = 0
function check(label, actual, expected) {
  const ok = JSON.stringify(actual) === JSON.stringify(expected)
  if (!ok) failures += 1
  console.log(`${ok ? 'OK  ' : 'FAIL'} ${label}${ok ? '' : `\n      получено: ${JSON.stringify(actual)}\n      ожидалось: ${JSON.stringify(expected)}`}`)
}
function checkTrue(label, value) {
  if (value !== true) failures += 1
  console.log(`${value === true ? 'OK  ' : 'FAIL'} ${label}`)
}

const RUN_OK = '20261206-120000-abcd'
const RUN_SECOND = '20261206-130000-beef'

/** Создать карантинный запуск с файлом внутри. */
async function makeRun(runId, content = 'payload') {
  const dir = join(home, 'session-trash', 'runs', runId)
  await mkdir(join(dir, 'sessions', 'proj'), { recursive: true })
  await writeFile(join(dir, 'sessions', 'proj', 'log.zstd'), content)
  await writeFile(join(dir, 'manifest.json'), JSON.stringify({
    schema: 1, runId, status: 'done', mode: 'quarantine',
    sessions: [{ id: 'session-x', state: 'moved' }],
  }), 'utf8')
  return dir
}

/** Поднять плагин с минимальным ctx и вернуть зарегистрированный маршрут. */
function startPlugin() {
  let handler = null
  const registered = []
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
  if (handler === null) throw new Error('маршрут не зарегистрирован')
  return { handler }
}

/** Вызвать маршрут и разобрать ответ. */
async function call(handler, method, path, body) {
  const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8')
  const req = {
    method, url: path, headers: { host: '127.0.0.1:1' },
    async *[Symbol.asyncIterator]() { if (payload !== null) yield payload },
  }
  let status = 0
  let text = ''
  const res = {
    writeHead(code) { status = code },
    end(chunk) { if (chunk !== undefined) text += String(chunk) },
  }
  await handler(req, res)
  let json = null
  try { json = JSON.parse(text) } catch { json = null }
  return { status, body: json }
}

console.log(`DSH_HOME для проверки: ${home}`)
console.log('')

const { handler } = startPlugin()

// 1. Состояние: пустой карантин сообщается без ошибок.
let reply = await call(handler, 'GET', '/session-trash/state')
check('state: код 200', reply.status, 200)
check('state: карантин пуст', reply.body.quarantine.runs, [])
check('state: объём 0', reply.body.quarantine.totalBytes, 0)

// 2. Карантин с двумя запусками: размеры и статусы читаются.
await makeRun(RUN_OK, 'x'.repeat(1000))
await makeRun(RUN_SECOND, 'y'.repeat(2000))
reply = await call(handler, 'GET', '/session-trash/state')
check('state: два запуска', reply.body.quarantine.runs.length, 2)
checkTrue('state: объём больше нуля', reply.body.quarantine.totalBytes > 3000)
check('state: статус взят из манифеста', reply.body.quarantine.runs[0].status, 'done')
check('state: id отсортированы', reply.body.quarantine.runs.map((r) => r.runId), [RUN_OK, RUN_SECOND])

// 3. Стирание одного запуска.
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: [RUN_OK] })
check('purge: код 200', reply.status, 200)
check('purge: удалён один', reply.body.removed, [RUN_OK])
checkTrue('purge: освобождено больше нуля', reply.body.freedBytes > 0)
check('purge: каталог исчез', existsSync(join(home, 'session-trash', 'runs', RUN_OK)), false)
check('purge: второй цел', existsSync(join(home, 'session-trash', 'runs', RUN_SECOND)), true)
check('purge: состояние вернулось', reply.body.quarantine.runs.map((r) => r.runId), [RUN_SECOND])

// 4. Безопасность: посторонний id не стирает ничего.
const outside = join(home, 'ВАЖНОЕ')
await mkdir(outside, { recursive: true })
await writeFile(join(outside, 'file.txt'), 'не трогать', 'utf8')

const attacks = [
  ['обход через ..', '../../ВАЖНОЕ'],
  ['абсолютный путь', outside],
  ['чужое имя', 'not-a-run-id'],
  ['пустая строка', ''],
  ['точка', '.'],
  ['вложенный путь', `${RUN_SECOND}/../../ВАЖНОЕ`],
]
for (const [label, runId] of attacks) {
  reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: [runId] })
  check(`защита (${label}): каталог не тронут`, existsSync(join(outside, 'file.txt')), true)
  check(`защита (${label}): отказ в отчёте`, reply.body.failed.length, 1)
  check(`защита (${label}): ничего не удалено`, reply.body.removed, [])
}
check('защита: карантинный запуск цел', existsSync(join(home, 'session-trash', 'runs', RUN_SECOND)), true)

// 5. Ссылка внутри карантина не даёт выйти наружу.
//
// Ссылки (junction) поддерживает не всякая файловая система: `tmpdir()` может
// лежать на томе, который их не создаёт. Тогда проверка пропускается с явным
// сообщением, потому что проверить её иначе нельзя.
const linkRun = '20261206-140000-cafe'
const outsideFile = join(outside, 'file.txt')
try {
  await symlink(outside, join(home, 'session-trash', 'runs', linkRun), 'junction')
  reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: [linkRun] })
  check('защита (ссылка): цель не тронута', existsSync(outsideFile), true)
  check('защита (ссылка): ссылка убрана из карантина',
    existsSync(join(home, 'session-trash', 'runs', linkRun)), false)
} catch (error) {
  const code = String(error.code ?? error.message)
  if (code === 'EPERM' || code === 'EISDIR' || code === 'ENOTSUP') {
    console.log(`ОК   защита (ссылка): пропущено — том не поддерживает ссылки (${code})`)
  } else {
    failures += 1
    console.log(`FAIL защита (ссылка): неожиданная ошибка ${code}`)
  }
}

// 6. Некорректные тела запроса отвергаются.
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', {})
check('тело без runIds: код 400', reply.status, 400)
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: [] })
check('пустой список: код 400', reply.status, 400)
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: 'нет' })
check('runIds не массив: код 400', reply.status, 400)
const many = Array.from({ length: 501 }, (_, index) => `20261206-1200${String(index).padStart(2, '0')}-aaaa`)
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: many })
check('слишком много запусков: код 400', reply.status, 400)

// 7. Посторонние каталоги в runs/ не считаются запусками.
await mkdir(join(home, 'session-trash', 'runs', 'не-запуск'), { recursive: true })
reply = await call(handler, 'GET', '/session-trash/state')
check('посторонний каталог не учтён', reply.body.quarantine.runs.map((r) => r.runId), [RUN_SECOND])

// 8. Карантина нет вовсе — это не ошибка.
await rm(join(home, 'session-trash', 'runs'), { recursive: true, force: true })
reply = await call(handler, 'GET', '/session-trash/state')
check('карантина нет: пусто', reply.body.quarantine.runs, [])
reply = await call(handler, 'POST', '/session-trash/purge-quarantine', { runIds: [RUN_SECOND] })
check('карантина нет: стирание сообщает об ошибке, а не падает', reply.status, 200)
check('карантина нет: ничего не удалено', reply.body.removed, [])

console.log('')
console.log(failures === 0 ? 'ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ' : `ПРОВАЛЕНО: ${failures}`)
await rm(home, { recursive: true, force: true })
process.exit(failures === 0 ? 0 : 1)
