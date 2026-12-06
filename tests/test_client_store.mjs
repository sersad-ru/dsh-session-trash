/**
 * Проверка клиентской логики плагина без браузера.
 *
 * `client.js` — модуль формата `window.__ModuleLoader__.load({ factory })`.
 * Здесь подставляются window, require('react'), fetch и ctx, после чего
 * проверяется главное: метка видна только у архивной сессии, поэтому
 * разархивация убирает её из интерфейса, даже если Host ещё не успел снять
 * метку (Host снимает её своим событием — это отдельная половина).
 */
import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const code = await readFile(join(here, '..', 'client.js'), 'utf8')

// ── Заглушка React ─────────────────────────────────────────────────────────
// useState хранит значения между отрисовками: иначе нельзя проверить поток
// подтверждения (нажатие «Стереть окончательно» показывает вторую кнопку).
const hookStates = []
let hookCursor = 0
const React = {
  createElement(type, props, ...children) { return { type, props: props ?? {}, children: children.flat() } },
  useState(initial) {
    const index = hookCursor
    hookCursor += 1
    if (hookStates.length <= index) {
      hookStates[index] = typeof initial === 'function' ? initial() : initial
    }
    const set = (value) => {
      hookStates[index] = typeof value === 'function' ? value(hookStates[index]) : value
    }
    return [hookStates[index], set]
  },
  // Эффекты выполняются сразу: страница настроек именно так и запускает
  // перечитывание состояния при открытии.
  useEffect(fn) { fn() },
  useCallback(fn) { return fn },
  useSyncExternalStore(subscribe, getSnapshot) { return getSnapshot() },
}

// ── Состояние, которым управляет тест ──────────────────────────────────────
// Задаётся ДО plugin.apply: стартовая загрузка читает /state, и ответ должен
// прийти уже с меткой (иначе refresh переиспользует пустой первый запрос).
const SID = 'session-archived-1'
let archivedIds = [SID]
/** Набор архива достоверен: до ответа хоста он пуст и ничего не значит. */
let archiveReady = true
let stateMarks = { [SID]: { markedAt: '2026-12-06T10:00:00.000Z', title: 'Тест', cwd: 'D:\\w', sizeBytes: 100, descendants: [] } }
let archiveListener = null
/** Карантин, который отдаёт сервер. */
let stateQuarantine = { runs: [], totalBytes: 0 }
/** Запросы стирания, полученные заглушкой fetch. */
const purgeCalls = []

const archiveSource = {
  getSnapshot: () => ({
    archivedSessionIds: [...archivedIds],
    items: [],
    pinnedSessionIds: [],
    phase: archiveReady ? 'ready' : 'pending',
    state: 'idle',
    error: null,
  }),
  subscribe(fn) { archiveListener = fn; return () => { archiveListener = null } },
}

globalThis.window = {
  __ModuleLoader__: { load(spec) { globalThis.__loaded = spec } },
  addEventListener() {},
  removeEventListener() {},
}
Object.defineProperty(globalThis, 'navigator', {
  value: { language: 'ru-RU' }, configurable: true, writable: true,
})

globalThis.fetch = async (url, options) => {
  const method = options?.method ?? 'GET'
  const target = String(url)
  if (target.endsWith('/purge-quarantine')) {
    const body = JSON.parse(options?.body ?? '{}')
    purgeCalls.push(body.runIds)
    const removed = body.runIds.filter((id) => stateQuarantine.runs.some((run) => run.runId === id))
    stateQuarantine = { runs: [], totalBytes: 0 }
    return {
      ok: true, status: 200,
      json: async () => ({ ok: true, removed, freedBytes: 84 * 1024, failed: [], quarantine: stateQuarantine }),
    }
  }
  const payload = method === 'GET'
    ? { ok: true, marks: stateMarks, lastRun: null, quarantine: stateQuarantine,
        command: 'python x delete --marked', scriptPath: 'x', strikeTitle: true }
    : { ok: true, marks: stateMarks }
  return { ok: true, status: 200, json: async () => payload }
}

const registered = []
const workspaces = { list: archiveSource }
const ctx = {
  logger: { warn: () => {} },
  effect(fn) { fn(); return () => {} },
  on() {},
  get(name) {
    if (name === 'workspaces') return workspaces
    if (name === 'contextMenus') return { register: () => () => {} }
    return undefined
  },
  inject(services, fn) {
    if (services.includes('workspaces')) fn({ get: (k) => (k === 'workspaces' ? workspaces : undefined) })
  },
  slots: {
    inject(_key, cb) { return cb() },
    register(options, component) { registered.push({ options, component }); return () => {} },
  },
  locale: {
    getLocale: () => ({ active: 'ru' }),
    subscribe: () => () => {},
    register: () => () => {},
    bind: () => (key) => key,
  },
}

// Загрузить модуль и применить плагин.
new Function('window', 'require', code)(globalThis.window, (name) => {
  if (name === 'react') return React
  throw new Error(`неожиданный require: ${name}`)
})
const plugin = globalThis.__loaded.factory((name) => {
  if (name === 'react') return React
  throw new Error(`неожиданный require: ${name}`)
})
plugin.apply(ctx)

const wait = () => new Promise((resolve) => setTimeout(resolve, 30))
function byId(id) {
  const entry = registered.find((r) => r.options.id === id)
  if (entry === undefined) throw new Error(`нет компонента ${id}`)
  return entry.component
}

let failures = 0
function check(label, actual, expected) {
  const ok = JSON.stringify(actual) === JSON.stringify(expected)
  if (!ok) failures += 1
  console.log(`${ok ? 'OK  ' : 'FAIL'} ${label}${ok ? '' : `\n      получено: ${JSON.stringify(actual)}\n      ожидалось: ${JSON.stringify(expected)}`}`)
}

const marker = byId('session-trash.marker')
const hover = byId('session-trash.hover')
const strike = byId('session-trash.strike')
const section = byId('session-trash')

/**
 * Отрисовать страницу настроек. Она зарегистрирована обёрткой
 * `(props) => h(SessionTrashSection, …)`, поэтому мало вызвать обёртку — нужно
 * вызвать и возвращённый компонент: именно его `useEffect` перечитывает /state.
 */
function renderPage() {
  const element = section({ close: () => {} })
  if (element !== null && typeof element === 'object' && typeof element.type === 'function') {
    return element.type(element.props)
  }
  return element
}

console.log('зарегистрированные точки:', registered.map((r) => r.options.id ?? r.options.key).join(', '))
console.log('')

// Порядок регистрации и идентификаторы.
check('набор точек', registered.map((r) => r.options.id ?? r.options.key).sort(),
  ['session-trash', 'session-trash.hover', 'session-trash.mark', 'session-trash.marker', 'session-trash.strike'])

/** Сменить набор архива так, как это делает DSH, и разбудить подписчика. */
function setArchived(ids) {
  archivedIds = ids
  if (archiveListener !== null) archiveListener()
}

// 1. Метка архивной сессии видна во всех трёх местах. Состояние уже задано
// выше, до apply, поэтому стартовая загрузка его и принесла.
renderPage()
await wait()

check('архивная + метка: значок нарисован', marker({ sessionId: SID }) !== null, true)
check('архивная + метка: строка в карточке есть', hover({ sessionId: SID }) !== null, true)
check('архивная + метка: правила зачёркивания есть', strike({}) !== null, true)
check('чужая сессия: значка нет', marker({ sessionId: 'session-other' }), null)
// 2. Разархивация: DSH убирает id из архива — метка исчезает сразу.
setArchived([])
await wait()

check('после разархивации: значка нет', marker({ sessionId: SID }), null)
check('после разархивации: строки в карточке нет', hover({ sessionId: SID }), null)
check('после разархивации: правил зачёркивания нет', strike({}), null)

// 3. Поздний ответ сервера с меткой не возвращает значок, пока сессия не в архиве.
stateMarks = { [SID]: { markedAt: 'x', title: 'Тест', descendants: [] } }
renderPage()
await wait()
check('сервер отдал метку, сессия не в архиве: значка нет', marker({ sessionId: SID }), null)

// 4. Сессия снова в архиве, но Host уже снял метку — значка нет.
setArchived([SID])
stateMarks = {}
renderPage()
await wait()
check('сессия снова в архиве, метки нет: значка нет', marker({ sessionId: SID }), null)

// 5. Метка и архив совпали снова — значок вернулся.
stateMarks = { [SID]: { markedAt: 'z', title: 'Тест', descendants: [] } }
renderPage()
await wait()
check('архив и метка совпали: значок вернулся', marker({ sessionId: SID }) !== null, true)

// 6. Сценарий пользователя: пометить, разархивировать, снова архивировать.
// Host снимает метку при разархивации, поэтому возврат в архив НЕ должен её
// воскрешать — иначе интерфейс покажет метку, которой на диске нет, а
// `delete --marked` молча пропустит такую сессию.
setArchived([SID])
stateMarks = { [SID]: { markedAt: 'сценарий', title: 'Тест', descendants: [] } }
renderPage()
await wait()
check('сценарий: метка появилась', marker({ sessionId: SID }) !== null, true)

// Шаг 3: разархивация. Host снимает метку у себя (stateMarks пустеет).
stateMarks = {}
setArchived([])
await wait()
check('сценарий: после разархивации значка нет', marker({ sessionId: SID }), null)

// Шаг 4: сессию возвращают в архив. Сервер метку не отдаёт — значка быть не должно.
stateMarks = {}
setArchived([SID])
renderPage()
await wait()
check('сценарий: возврат в архив не воскрешает метку', marker({ sessionId: SID }), null)
check('сценарий: правила зачёркивания тоже нет', strike({}), null)

// 7. До готовности набора архива метки не стираются: хост ещё не ответил,
//    набор пуст, но это не значит «архива нет».
archiveReady = false
archivedIds = []
stateMarks = { [SID]: { markedAt: 'ранняя метка', title: 'Тест', descendants: [] } }
if (archiveListener !== null) archiveListener()
renderPage()
await wait()
check('набор архива ещё не готов: метка не стёрта', marker({ sessionId: SID }) !== null, true)

// 8. Хост ответил: набор архива не содержит сессию — метка исчезает.
archiveReady = true
archivedIds = []
if (archiveListener !== null) archiveListener()
await wait()
check('набор готов, сессии в архиве нет: значка нет', marker({ sessionId: SID }), null)

// ── 9. Блок карантина на странице ─────────────────────────────────────────
// Пустой карантин: показывается «пусто», кнопки стирания нет.
//
// Отрисовка идёт дважды: первый вызов запускает перечитывание состояния, но
// дерево строится по снимку ДО ответа сервера. Второй вызов, после ожидания,
// и даёт то, что видит пользователь.
const page = () => {
  hookCursor = 0
  const element = section({ close: () => {} })
  return element.type(element.props)
}
/**
 * Отрисовать страницу и дождаться, пока состояние перечитается.
 *
 * Одной отрисовки мало: она запускает `refresh`, но дерево строится по снимку
 * ДО ответа сервера. Каждый следующий вызов запускает ещё одно перечитывание,
 * поэтому цикл повторяется, пока снимок не перестанет меняться.
 */
async function draw() {
  let tree = page()
  let previous = ''
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await wait()
    tree = page()
    const text = textIn(tree)
    if (text === previous) break
    previous = text
  }
  return tree
}
/** Найти в дереве узлы по предикату. */
function nodes(element, predicate, out = []) {
  if (element === null || element === undefined || typeof element !== 'object') return out
  if (Array.isArray(element)) { for (const item of element) nodes(item, predicate, out); return out }
  predicate(element) && out.push(element)
  for (const child of element.children ?? []) nodes(child, predicate, out)
  return out
}
const buttonsOf = (tree) => nodes(tree, (n) => n.type === 'button')
const textsOf = (tree) => nodes(tree, (n) => typeof n === 'string' || typeof n === 'number').flat()
function textIn(tree) {
  const collect = (element, out = []) => {
    if (element === null || element === undefined) return out
    if (typeof element === 'string' || typeof element === 'number') { out.push(String(element)); return out }
    if (Array.isArray(element)) { for (const item of element) collect(item, out); return out }
    if (typeof element === 'object') for (const child of element.children ?? []) collect(child, out)
    return out
  }
  return collect(tree).join(' | ')
}

stateQuarantine = { runs: [], totalBytes: 0 }
let tree = await draw()
check('карантин пуст: сказано «пусто»', textIn(tree).includes('Карантин пуст'), true)
check('карантин пуст: кнопки стирания нет',
  buttonsOf(tree).some((b) => textIn(b).includes('Стереть')), false)

// Карантин с запуском: объём показан, кнопка есть, стирание спрашивает подтверждение.
stateQuarantine = { runs: [{ runId: '20261206-120000-abcd', bytes: 86_000, status: 'done', kind: 'delete', sessions: 2 }], totalBytes: 86_000 }
tree = await draw()
check('карантин есть: объём показан', textIn(tree).includes('84'), true)
const purgeButton = buttonsOf(tree).find((b) => textIn(b).includes('Стереть окончательно'))
check('карантин есть: кнопка стирания на месте', purgeButton !== undefined, true)
check('карантин есть: пока ничего не стёрто', purgeCalls.length, 0)

// Нажатие показывает подтверждение, а не стирает сразу.
purgeButton.props.onClick()
tree = page()
check('после нажатия: подтверждение показано', textIn(tree).includes('Стереть карантин окончательно?'), true)
check('после нажатия: стирания ещё не было', purgeCalls.length, 0)

// Отмена не стирает.
const cancelButton = buttonsOf(tree).find((b) => textIn(b).includes('Отмена'))
cancelButton.props.onClick()
tree = page()
check('отмена: подтверждение снято', textIn(tree).includes('Стереть карантин окончательно?'), false)
check('отмена: стирания не было', purgeCalls.length, 0)

// Подтверждение стирает и передаёт именно id из состояния.
// Кнопка подтверждения называется ровно «Стереть» — искать надо по точному
// тексту, иначе находится «Стереть окончательно», которая лишь открывает вопрос.
buttonsOf(tree).find((b) => textIn(b).includes('Стереть окончательно')).props.onClick()
tree = page()
const eraseButton = buttonsOf(tree).find((b) => textIn(b) === 'Стереть')
check('подтверждение: кнопка «Стереть» найдена', eraseButton !== undefined, true)
eraseButton.props.onClick()
await wait()
tree = await draw()
check('подтверждение: передан верный id', purgeCalls, [['20261206-120000-abcd']])
check('подтверждение: показан итог', textIn(tree).includes('Карантин стёрт'), true)

console.log('')
console.log(failures === 0 ? 'ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ' : `ПРОВАЛЕНО: ${failures}`)
process.exit(failures === 0 ? 0 : 1)