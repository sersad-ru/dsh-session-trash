/**
 * Web Client half of `dsh-session-trash`.
 *
 * Seats:
 *   - `contextMenu.icon`  the trash glyph used by the menu action;
 *   - a `session` context-menu action that marks or unmarks one archived session;
 *   - `sidebar.session.row.trailing`  a non-interactive trash marker;
 *   - `sidebar.session.row.hover`  one hover-card line;
 *   - `shell.overlay`  a single `<style>` element that strikes through the title
 *     of a marked row;
 *   - `settings.section`  the "Session trash" page: the marked list, the command,
 *     and the last run.
 *
 * The page talks to the Host half over `<prefix>/state` (GET) and
 * `<prefix>/mark`, `<prefix>/unmark`, `<prefix>/unmark-all` (POST).
 *
 * Every seat reads one shared store, refreshed on start, after each mutation,
 * when the window regains focus, and when the settings page opens.
 */

window.__ModuleLoader__.load({
  id: 'dsh-session-trash',
  factory(require) {
    'use strict'

    const React = require('react')
    const h = React.createElement
    const useState = React.useState
    const useEffect = React.useEffect
    const useCallback = React.useCallback
    const useSyncExternalStore = React.useSyncExternalStore

    const PREFIX = '/session-trash'
    const ICON_KEY = 'session-trash.mark'
    const SECTION_ID = 'session-trash'

    // ── Тексты ──────────────────────────────────────────────────────────────
    // Словари лежат здесь, а не в locale/*.json: те файлы читает Plugin Manager
    // для карточки плагина, не загружая код. Строки интерфейса идут через
    // ctx.locale, чтобы смена языка перерисовывала компоненты.
    const STRINGS = {
      en: {
        menuMark: 'Mark for deletion',
        menuUnmark: 'Unmark',
        menuFailed: 'Could not change the mark',
        markerAria: 'Marked for deletion',
        hoverLine: 'Marked for deletion',
        section: 'Session trash',
        intro: 'These archived sessions are marked for deletion. The command below deletes them, while DSH is closed.',
        howToMark: 'To mark a session: open View options in the sidebar and choose All conversations (show archived), then right-click the session and choose Mark for deletion. Archived sessions are hidden by default.',
        empty: 'No sessions are marked for deletion.',
        colTitle: 'Title',
        colCwd: 'Project',
        colSize: 'Size',
        colMarkedAt: 'Marked',
        colChildren: 'Child sessions',
        unmark: 'Unmark',
        unmarkAll: 'Unmark all',
        refresh: 'Refresh',
        howTo: 'How to delete',
        noDelete: 'The plugin marks sessions only. Nothing is deleted until you run the command below with DSH closed, and the data is moved to a quarantine folder you can restore from.',
        step1: 'Quit DSH completely — in Desktop choose Quit in the application or tray menu. Closing the window leaves DSH running in the background.',
        step2: 'Then run this command in a terminal:',
        copy: 'Copy',
        copied: 'Copied',
        copyFailed: 'Could not copy',
        lastRun: 'Last run',
        lastRunNone: 'No prune run yet.',
        lastRunSummary: (count, size) => `Deleted ${count} session(s), freed ${size}.`,
        lastRunRestore: 'Restore this run:',
        quarantine: 'Quarantine',
        quarantineNone: 'Quarantine is empty.',
        quarantineSummary: (runs, size) => `${runs} run(s), ${size} in total.`,
        quarantineHint: 'Deleted sessions and their logs are kept here until you erase them. Restore is possible while they remain.',
        quarantinePurge: 'Erase permanently',
        quarantineConfirm: (size) => `Erase the quarantine permanently? ${size} will be freed and restoring will become impossible.`,
        quarantineErase: 'Erase',
        quarantineCancel: 'Cancel',
        quarantineDone: (size) => `Quarantine erased: ${size} freed.`,
        quarantinePartial: (done, failed) => `Erased: ${done}. Failed: ${failed}.`,
        scriptMissing: 'The prune script was not found in the installed package.',
        errorText: 'Could not read the mark list',
        errorUnauthorized: 'This page is not authorised for the mark list. Reload the page; if it persists, reopen DSH.',
      },
      ru: {
        menuMark: 'Пометить к удалению',
        menuUnmark: 'Снять метку',
        menuFailed: 'Не удалось изменить метку',
        markerAria: 'Помечена к удалению',
        hoverLine: 'Помечена к удалению',
        section: 'Удаление сессий',
        intro: 'Эти архивные сессии помечены к удалению. Удаляет их команда ниже, при выключенном DSH.',
        howToMark: 'Как пометить сессию: откройте View options в боковой панели и выберите «All conversations (show archived)», затем щёлкните сессию правой кнопкой и выберите «Пометить к удалению». По умолчанию архивные сессии скрыты.',
        empty: 'Помеченных к удалению сессий нет.',
        colTitle: 'Заголовок',
        colCwd: 'Проект',
        colSize: 'Размер',
        colMarkedAt: 'Помечена',
        colChildren: 'Дочерних',
        unmark: 'Снять метку',
        unmarkAll: 'Снять все метки',
        refresh: 'Обновить',
        howTo: 'Как удалить',
        noDelete: 'Плагин только помечает сессии. Ничего не удаляется, пока вы не выполните команду ниже при выключенном DSH; данные переносятся в карантин, откуда их можно вернуть.',
        step1: 'Полностью выйдите из DSH — в Desktop выберите «Выйти» в меню приложения или значка в трее. Закрытие окна оставляет DSH работать в фоне.',
        step2: 'Затем выполните эту команду в терминале:',
        copy: 'Скопировать',
        copied: 'Скопировано',
        copyFailed: 'Не удалось скопировать',
        lastRun: 'Последний запуск',
        lastRunNone: 'Запусков удаления ещё не было.',
        lastRunSummary: (count, size) => `Удалено сессий: ${count}, освобождено ${size}.`,
        lastRunRestore: 'Восстановить этот запуск:',
        quarantine: 'Карантин',
        quarantineNone: 'Карантин пуст.',
        quarantineSummary: (runs, size) => `Запусков: ${runs}, всего ${size}.`,
        quarantineHint: 'Здесь лежат удалённые сессии и их логи, пока вы их не сотрёте. Пока они тут, возможно восстановление.',
        quarantinePurge: 'Стереть окончательно',
        quarantineConfirm: (size) => `Стереть карантин окончательно? Освободится ${size}, восстановление станет невозможным.`,
        quarantineErase: 'Стереть',
        quarantineCancel: 'Отмена',
        quarantineDone: (size) => `Карантин стёрт: освобождено ${size}.`,
        quarantinePartial: (done, failed) => `Стёрто: ${done}. Не удалось: ${failed}.`,
        scriptMissing: 'Скрипт удаления не найден в установленном пакете.',
        errorText: 'Не удалось прочитать список меток',
        errorUnauthorized: 'Эта страница не авторизована для списка меток. Перезагрузите страницу; если не помогает, перезапустите DSH.',
      },
    }

    /** Язык по локали харнесса, иначе по языку браузера. */
    function detectLang(locale) {
      let active = ''
      try {
        active = String(locale?.getLocale?.()?.active ?? '')
      } catch {
        active = ''
      }
      const raw = active !== ''
        ? active
        : (typeof navigator === 'undefined' ? 'en' : String(navigator.language || 'en'))
      return raw.toLowerCase().startsWith('ru') ? 'ru' : 'en'
    }

    // ── Хранилище меток на клиенте ───────────────────────────────────────────
    /**
     * Хранилище меток, общее для всех точек интерфейса.
     *
     * Источника два. `/state` — собственный учёт меток на Host; набор архива
     * (`ctx.workspaces.list`) говорит, какие сессии всё ещё в архиве. Нужны оба:
     * разархивация — действие DSH, а не плагина, поэтому Host метку снимает, но
     * клиент об этом не узнаёт сам.
     *
     * Правило одно: метка существует только у архивной сессии. Оно применяется и
     * к тому, что пришло с сервера, и к тому, что уже лежит в кэше, — поэтому
     * метка, снятая Host при разархивации, не воскресает, когда сессию возвращают
     * в архив. Пока набор архива неизвестен (хост ещё не ответил), метки не
     * фильтруются: иначе пустой набор при первой загрузке стёр бы их все.
     */
    function createStore(locale) {
      let snapshot = { loading: true, error: '', marks: {}, lastRun: null, quarantine: { runs: [], totalBytes: 0 }, command: null, scriptPath: null, strikeTitle: true }
      const listeners = new Set()
      let inFlight = null
      /** Метки с сервера, уже приведённые к правилу «только архивные». */
      let rawMarks = {}
      /** Архивные id сессий; null, пока набор архива неизвестен. */
      let archived = null
      /** Достоверен ли набор архива: до ответа хоста он пуст и ничего не значит. */
      let archiveReady = false

      function emit() {
        for (const listener of listeners) listener()
      }

      /**
       * Оставить только метки архивных сессий.
       * @param marks - метки с сервера или из кэша.
       * @returns допустимые метки; копия входа, пока набор архива неизвестен.
       */
      function normalize(marks) {
        if (!archiveReady || archived === null) return { ...marks }
        const out = {}
        for (const sessionId of Object.keys(marks)) {
          if (archived.has(sessionId)) out[sessionId] = marks[sessionId]
        }
        return out
      }

      function publish(next) {
        if (next.marks !== undefined) {
          rawMarks = normalize(next.marks)
          delete next.marks
        }
        snapshot = { ...snapshot, ...next, marks: rawMarks }
        emit()
      }

      async function request(method, path, body) {
        const response = await fetch(`${PREFIX}${path}`, {
          method,
          credentials: 'same-origin',
          headers: { accept: 'application/json', 'content-type': 'application/json' },
          body: body === undefined ? undefined : JSON.stringify(body),
        })
        const data = await response.json().catch(() => null)
        if (!response.ok || data === null || data.ok === false) {
          throw new Error((data && data.error) || `HTTP ${response.status}`)
        }
        return data
      }

      /** Перечитать состояние; параллельные вызовы переиспользуют один запрос. */
      function refresh() {
        if (inFlight !== null) return inFlight
        inFlight = request('GET', '/state')
          .then((data) => {
            publish({ loading: false, error: '', marks: data.marks ?? {},
              lastRun: data.lastRun ?? null,
              quarantine: data.quarantine ?? { runs: [], totalBytes: 0 },
              command: data.command ?? null,
              scriptPath: data.scriptPath ?? null, strikeTitle: data.strikeTitle !== false })
          })
          .catch((error) => {
            publish({ loading: false, error: String(error && error.message ? error.message : error) })
          })
          .finally(() => { inFlight = null })
        return inFlight
      }

      async function mutate(path, body) {
        try {
          const data = await request('POST', path, body)
          publish({ marks: data.marks ?? {}, error: '' })
        } catch (error) {
          const reason = String(error && error.message ? error.message : error)
          publish({ error: reason })
          throw error
        }
      }

      return {
        subscribe(listener) {
          listeners.add(listener)
          return () => { listeners.delete(listener) }
        },
        getSnapshot() { return snapshot },
        refresh,
        /** Разбудить подписчиков: язык сменился, тексты надо перерисовать. */
        notifyLocale() { emit() },
        /**
         * Принять набор архива от хоста.
         * @param ids - архивные id сессий.
         * @param ready - достоверен ли набор; до ответа хоста он пуст и не значит
         *   «архива нет», поэтому в этом состоянии метки не трогаются.
         */
        setArchived(ids, ready) {
          archiveReady = ready === true
          archived = archiveReady ? new Set(ids) : null
          // Метка неархивной сессии не просто скрывается, а забывается: на диске
          // её уже нет, и возврат сессии в архив не должен её воскрешать.
          rawMarks = normalize(rawMarks)
          snapshot = { ...snapshot, marks: rawMarks }
          emit()
        },
        mark(sessionId, displayTitle) { return mutate('/mark', { sessionId, displayTitle }) },
        unmark(sessionId) { return mutate('/unmark', { sessionId }) },
        unmarkAll() { return mutate('/unmark-all', {}) },
        /**
         * Стереть каталоги карантина окончательно.
         *
         * Отдельный запрос, а не `mutate`: ответ несёт итог стирания и новое
         * состояние карантина, а не набор меток.
         * @param runIds - идентификаторы запусков.
         * @returns `{ removed, freedBytes, failed }`.
         */
        async purgeQuarantine(runIds) {
          const data = await request('POST', '/purge-quarantine', { runIds })
          if (data.quarantine !== undefined) {
            snapshot = { ...snapshot, quarantine: data.quarantine, error: '' }
            emit()
          }
          return { removed: data.removed ?? [], freedBytes: data.freedBytes ?? 0,
            failed: data.failed ?? [] }
        },
        lang() { return detectLang(locale) },
      }
    }

    // ── Значок корзины ───────────────────────────────────────────────────────
    // Всё рисуется currentColor: значок наследует цвет места (токен темы у
    // строки сессии, цвет пункта меню), поэтому одинаково выглядит в светлой и
    // тёмной теме и не приносит в интерфейс собственных литеральных цветов.
    //
    // viewBox обрезан до "8 8 24 24" (а не 0 0 36 36): геометрия та же, но без
    // пустых полей вокруг. Чернила занимают 22.65 единицы из 24 (94% вместо
    // 63%), поэтому при том же размере значка он читается наравне со штатными
    // иконками строки (архив — 14px и почти полное заполнение бокса). Прежний
    // широкий viewBox делал штрихи тоньше (0.87px вместо 1.4px) и визуально
    // вдвое мельче.
    function TrashGlyph(props) {
      const size = props.size ?? 14
      return h('svg', {
        viewBox: '8 8 24 24', width: size, height: size,
        'aria-hidden': true, focusable: 'false',
        style: { display: 'block' },
      },
        h('path', {
          d: 'M12 12.5 h12 l-1.1 15.2 a2.4 2.4 0 0 1 -2.4 2.2 h-5 a2.4 2.4 0 0 1 -2.4 -2.2 Z',
          fill: 'none', stroke: 'currentColor', strokeWidth: 2.4, strokeLinejoin: 'round',
        }),
        h('path', { d: 'M9.6 11.2 h16.8', fill: 'none', stroke: 'currentColor', strokeWidth: 2.8, strokeLinecap: 'round' }),
        h('path', { d: 'M14.6 8.2 h6.8 a1.3 1.3 0 0 1 1.3 1.3 v1.7 h-9.4 v-1.7 a1.3 1.3 0 0 1 1.3 -1.3 Z', fill: 'currentColor' }),
        h('path', { d: 'M15.7 16.2 v9.4 M20.3 16.2 v9.4', fill: 'none', stroke: 'currentColor', strokeWidth: 1.9, strokeLinecap: 'round', opacity: 0.65 }),
        h('path', { d: 'M25 24.4 l4.6 4.6 M29.6 24.4 l-4.6 4.6', fill: 'none', stroke: 'currentColor', strokeWidth: 2.4, strokeLinecap: 'round' }),
      )
    }

    // ── Мелкие элементы страницы настроек ────────────────────────────────────
    const S = {
      page: { display: 'flex', flexDirection: 'column', gap: '14px', padding: '4px 0 16px', fontSize: '13px', color: 'var(--dsw-alias-label-primary)' },
      muted: { margin: 0, color: 'var(--dsw-alias-label-secondary)', fontSize: '12px', lineHeight: 1.5 },
      h: { margin: 0, fontSize: '14px', fontWeight: 600, color: 'var(--dsw-alias-label-primary)' },
      bar: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' },
      button: {
        cursor: 'pointer', border: '1px solid var(--dsw-alias-border-l2)', background: 'transparent',
        color: 'var(--dsw-alias-label-primary)', borderRadius: '6px', padding: '4px 10px', fontSize: '12px',
      },
      buttonPrimary: {
        cursor: 'pointer', border: '1px solid var(--dsw-alias-brand-primary)', background: 'transparent',
        color: 'var(--dsw-alias-brand-primary)', borderRadius: '6px', padding: '4px 10px', fontSize: '12px',
      },
      table: { width: '100%', borderCollapse: 'collapse', fontSize: '12px' },
      th: {
        textAlign: 'left', padding: '6px 8px', color: 'var(--dsw-alias-label-secondary)',
        fontWeight: 500, borderBottom: '1px solid var(--dsw-alias-border-l1)', whiteSpace: 'nowrap',
      },
      td: { padding: '7px 8px', borderBottom: '1px solid var(--dsw-alias-border-l1)', verticalAlign: 'top' },
      code: {
        display: 'block', whiteSpace: 'pre-wrap', wordBreak: 'break-all', padding: '8px 10px',
        background: 'var(--dsw-alias-bg-layer-2)', border: '1px solid var(--dsw-alias-border-l1)',
        borderRadius: '6px', fontFamily: 'ui-monospace, SFMono-Regular, Consolas, monospace', fontSize: '11.5px',
        color: 'var(--dsw-alias-label-primary)',
      },
      error: { margin: 0, color: 'var(--dsw-alias-state-error-primary)', fontSize: '12px' },
      card: {
        border: '1px solid var(--dsw-alias-border-l1)', borderRadius: '8px', padding: '12px',
        background: 'var(--dsw-alias-bg-layer-1)', display: 'flex', flexDirection: 'column', gap: '8px',
      },
    }

    /** Человекочитаемый размер. */
    function formatSize(bytes) {
      const value = Number(bytes) || 0
      if (value < 1024) return `${value} Б`
      if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} КБ`
      return `${(value / (1024 * 1024)).toFixed(1)} МБ`
    }

    /** Дата ISO в короткий локальный вид. */
    function formatDate(value) {
      if (typeof value !== 'string' || value === '') return '—'
      const when = new Date(value)
      if (Number.isNaN(when.getTime())) return value
      return when.toLocaleString()
    }

    /** Короткий путь проекта: последние два сегмента. */
    function shortPath(value) {
      if (typeof value !== 'string' || value === '') return '—'
      const parts = value.split(/[\\/]+/).filter((part) => part !== '')
      return parts.slice(-2).join('/') || value
    }

    /** Строка команды восстановления для последнего запуска. */
    function restoreCommand(scriptPath, runId) {
      if (typeof scriptPath !== 'string' || scriptPath === '' || typeof runId !== 'string') return null
      return `python "${scriptPath}" restore ${runId}`
    }

    // ── Страница настроек ────────────────────────────────────────────────────
    function SessionTrashSection(props) {
      const store = props.store
      const state = useSyncExternalStore(store.subscribe, store.getSnapshot)
      const [copied, setCopied] = useState('')
      const [confirming, setConfirming] = useState(false)
      const [purgeNote, setPurgeNote] = useState('')
      const [busy, setBusy] = useState(false)
      const t = STRINGS[store.lang()]

      // Открытие страницы — повод перечитать состояние.
      useEffect(() => { void store.refresh() }, [store])

      const copy = useCallback((text, key) => {
        const write = navigator.clipboard?.writeText?.(text)
        if (write === undefined) {
          setCopied(t.copyFailed)
          return
        }
        write.then(() => {
          setCopied(key)
          setTimeout(() => setCopied(''), 1500)
        }).catch(() => setCopied(t.copyFailed))
      }, [t])

      // Стирание необратимо, поэтому спрашиваем подтверждение, а не полагаемся
      // на случайное нажатие. Размер фиксируем на момент вопроса.
      const eraseQuarantine = useCallback((runIds) => {
        setBusy(true)
        setPurgeNote('')
        store.purgeQuarantine(runIds).then((result) => {
          setBusy(false)
          setConfirming(false)
          const freed = formatSize(result.freedBytes)
          setPurgeNote(result.failed.length === 0
            ? t.quarantineDone(freed)
            : t.quarantinePartial(result.removed.length, result.failed.length))
        }).catch((error) => {
          setBusy(false)
          setConfirming(false)
          setPurgeNote(String(error && error.message ? error.message : error))
        })
      }, [store, t])

      const marks = state.marks ?? {}
      const ids = Object.keys(marks)
      const lastRun = state.lastRun
      const restore = lastRun !== null && typeof lastRun.runId === 'string'
        ? restoreCommand(state.scriptPath, lastRun.runId)
        : null
      const quarantine = state.quarantine ?? { runs: [], totalBytes: 0 }
      const quarantineRuns = Array.isArray(quarantine.runs) ? quarantine.runs : []
      const quarantineBytes = Number(quarantine.totalBytes) || 0

      // 401 означает, что сессия страницы не авторизована для этого маршрута;
      // пользователю полезнее совет перезагрузить страницу, чем код HTTP.
      const errorText = state.error === 'unauthorized'
        ? t.errorUnauthorized
        : `${t.errorText}: ${state.error}`

      const rows = ids.map((sessionId) => {
        const entry = marks[sessionId] ?? {}
        return h('tr', { key: sessionId },
          h('td', { style: S.td },
            h('div', { style: { display: 'flex', alignItems: 'center', gap: '6px' } },
              h('span', { style: { color: 'var(--dsw-alias-state-warn-primary)', display: 'flex' } },
                h(TrashGlyph, { size: 14 })),
              h('span', null, typeof entry.title === 'string' && entry.title !== '' ? entry.title : sessionId.slice(0, 24)),
            ),
          ),
          h('td', { style: { ...S.td, color: 'var(--dsw-alias-label-secondary)' }, title: entry.cwd ?? '' },
            shortPath(entry.cwd)),
          h('td', { style: { ...S.td, whiteSpace: 'nowrap', color: 'var(--dsw-alias-label-secondary)' } },
            formatSize(entry.sizeBytes)),
          h('td', { style: { ...S.td, whiteSpace: 'nowrap', color: 'var(--dsw-alias-label-secondary)' } },
            formatDate(entry.markedAt)),
          h('td', { style: { ...S.td, color: 'var(--dsw-alias-label-secondary)' } },
            Array.isArray(entry.descendants) ? String(entry.descendants.length) : '0'),
          h('td', { style: { ...S.td, textAlign: 'right' } },
            h('button', {
              type: 'button', style: S.button,
              onClick: () => { void store.unmark(sessionId).catch(() => undefined) },
            }, t.unmark),
          ),
        )
      })

      return h('div', { style: S.page },
        h('p', { style: S.muted }, t.intro),

        // Как пометить сессию: архивные строки по умолчанию скрыты, поэтому без
        // этой подсказки пользователь может не найти сам пункт меню.
        h('p', { style: S.muted }, t.howToMark),

        state.error !== '' ? h('p', { style: S.error }, errorText) : null,

        h('div', { style: S.bar },
          h('button', {
            type: 'button', style: S.button, disabled: state.loading,
            onClick: () => { void store.refresh() },
          }, t.refresh),
          h('button', {
            type: 'button', style: S.buttonPrimary, disabled: ids.length === 0,
            onClick: () => { void store.unmarkAll().catch(() => undefined) },
          }, t.unmarkAll),
        ),

        ids.length === 0
          ? h('p', { style: S.muted }, t.empty)
          : h('table', { style: S.table },
            h('thead', null,
              h('tr', null,
                h('th', { style: S.th }, t.colTitle),
                h('th', { style: S.th }, t.colCwd),
                h('th', { style: S.th }, t.colSize),
                h('th', { style: S.th }, t.colMarkedAt),
                h('th', { style: S.th }, t.colChildren),
                h('th', { style: S.th }),
              ),
            ),
            h('tbody', null, rows),
          ),

        h('div', { style: S.card },
          h('h3', { style: S.h }, t.howTo),
          // Явно: плагин не удаляет. Иначе метка читается как «уже удалено».
          h('p', { style: S.muted }, t.noDelete),
          h('p', { style: S.muted }, t.step1),
          h('p', { style: S.muted }, t.step2),
          typeof state.command === 'string' && state.command !== ''
            ? h('code', { style: S.code }, state.command)
            : h('p', { style: S.muted }, t.scriptMissing),
          typeof state.command === 'string' && state.command !== ''
            ? h('div', { style: S.bar },
              h('button', {
                type: 'button', style: S.button,
                onClick: () => copy(state.command, 'command'),
              }, copied === 'command' ? t.copied : t.copy),
              copied === t.copyFailed ? h('span', { style: S.error }, t.copyFailed) : null,
            )
            : null,
        ),

        h('div', { style: S.card },
          h('h3', { style: S.h }, t.lastRun),
          lastRun === null
            ? h('p', { style: S.muted }, t.lastRunNone)
            : h('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } },
              h('p', { style: S.muted },
                t.lastRunSummary(Array.isArray(lastRun.deleted) ? lastRun.deleted.length : 0,
                  formatSize(lastRun.freedBytes))),
              h('p', { style: S.muted }, `${formatDate(lastRun.finishedAt)} · ${String(lastRun.runId ?? '')} · ${String(lastRun.mode ?? '')}`),
              restore !== null
                ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } },
                  h('p', { style: S.muted }, t.lastRunRestore),
                  h('code', { style: S.code }, restore),
                  h('div', { style: S.bar },
                    h('button', {
                      type: 'button', style: S.button,
                      onClick: () => copy(restore, 'restore'),
                    }, copied === 'restore' ? t.copied : t.copy),
                  ),
                )
                : null,
            ),
        ),

        h('div', { style: S.card },
          h('h3', { style: S.h }, t.quarantine),
          quarantineRuns.length === 0
            ? h('p', { style: S.muted }, t.quarantineNone)
            : h('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } },
              h('p', { style: S.muted },
                t.quarantineSummary(quarantineRuns.length, formatSize(quarantineBytes))),
              h('p', { style: S.muted }, t.quarantineHint),
              confirming
                ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } },
                  h('p', { style: { ...S.muted, color: 'var(--dsw-alias-state-warn-primary)' } },
                    t.quarantineConfirm(formatSize(quarantineBytes))),
                  h('div', { style: S.bar },
                    h('button', {
                      type: 'button',
                      style: { ...S.button, color: 'var(--dsw-alias-state-error-primary)' },
                      disabled: busy,
                      onClick: () => eraseQuarantine(quarantineRuns.map((run) => run.runId)),
                    }, t.quarantineErase),
                    h('button', {
                      type: 'button', style: S.button,
                      disabled: busy,
                      onClick: () => setConfirming(false),
                    }, t.quarantineCancel),
                  ),
                )
                : h('div', { style: S.bar },
                  h('button', {
                    type: 'button', style: S.button,
                    disabled: busy,
                    onClick: () => { setPurgeNote(''); setConfirming(true) },
                  }, t.quarantinePurge),
                ),
            ),
          purgeNote !== ''
            ? h('p', { style: S.muted, role: 'status' }, purgeNote)
            : null,
        ),
      )
    }

    // ── Значок в строке сессии ───────────────────────────────────────────────
    function makeRowMarker(store) {
      return function RowMarker(props) {
        const state = useSyncExternalStore(store.subscribe, store.getSnapshot)
        const entry = state.marks?.[props.sessionId]
        if (entry === undefined) return null
        const t = STRINGS[store.lang()]
        return h('span', {
          role: 'img',
          'aria-label': t.markerAria,
          title: t.hoverLine,
          style: {
            display: 'inline-flex', alignItems: 'center', marginLeft: '4px',
            color: 'var(--dsw-alias-state-warn-primary)', flex: '0 0 auto',
          },
        }, h(TrashGlyph, { size: 14 }))
      }
    }

    // ── Строка в карточке при наведении ──────────────────────────────────────
    function makeHoverLine(store) {
      return function HoverLine(props) {
        const state = useSyncExternalStore(store.subscribe, store.getSnapshot)
        const entry = state.marks?.[props.sessionId]
        if (entry === undefined) return null
        const t = STRINGS[store.lang()]
        return h('div', {
          style: { display: 'flex', alignItems: 'center', gap: '5px', color: 'var(--dsw-alias-state-warn-primary)', fontSize: '12px' },
        },
          h('span', { style: { display: 'flex' } }, h(TrashGlyph, { size: 12 })),
          h('span', null, `${t.hoverLine} · ${formatDate(entry.markedAt)}`),
        )
      }
    }

    // ── Зачёркивание заголовка ───────────────────────────────────────────────
    // Штатного слота для заголовка строки нет, поэтому это декоративное
    // правило CSS по атрибуту строки. Если разметка строки изменится, правило
    // просто перестанет действовать — основной признак (значок) останется.
    function makeStyleSeat(store) {
      return function StrikeStyles() {
        const state = useSyncExternalStore(store.subscribe, store.getSnapshot)
        if (state.strikeTitle !== true) return null
        const ids = Object.keys(state.marks ?? {})
        if (ids.length === 0) return null
        const rules = ids.map((sessionId) => {
          const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
            ? CSS.escape(sessionId)
            : sessionId.replace(/["\\]/g, '\\$&')
          return `[data-row-key="session:${escaped}"] > span:nth-child(2){text-decoration:line-through;text-decoration-thickness:1px;}`
        }).join('\n')
        return h('style', { 'data-session-trash': '' }, rules)
      }
    }

    return {
      // Только те сервисы, без которых плагин бессмысленен. `workspaces` и
      // `contextMenus` подключаются реактивно ниже: профиль без них оставит
      // без меню, но значок, зачёркивание и страница настроек продолжат работать.
      inject: ['slots', 'locale'],
      apply(ctx) {
        let locale
        try {
          locale = ctx.locale
        } catch {
          locale = undefined
        }
        const store = createStore(locale)

        // Стартовая загрузка, обновление при возврате фокуса и при смене языка.
        ctx.effect(() => {
          void store.refresh()
          const onFocus = () => { void store.refresh() }
          window.addEventListener('focus', onFocus)
          let offLocale
          try {
            offLocale = locale?.subscribe?.(() => { store.notifyLocale() })
          } catch {
            offLocale = undefined
          }
          return () => {
            window.removeEventListener('focus', onFocus)
            if (typeof offLocale === 'function') offLocale()
          }
        }, 'session-trash: store sync')

        // Следим за набором архива: разархивация — действие DSH, и метка должна
        // пропасть из интерфейса сразу, не дожидаясь ответа сервера.
        ctx.inject(['workspaces'], (archiveCtx) => {
          const workspaces = archiveCtx.get('workspaces')
          if (workspaces === undefined) return
          ctx.effect(() => {
            const read = () => {
              try {
                const view = workspaces.list.getSnapshot()
                // Набор достоверен только когда хост ответил и это не ошибка:
                // до тех пор пустой набор не значит «архива нет».
                const ready = view.phase === 'ready' && view.state !== 'error'
                store.setArchived(view.archivedSessionIds, ready)
              } catch {
                // Набор недоступен — оставляем метки как есть.
              }
            }
            read()
            const off = workspaces.list.subscribe(read)
            return () => { if (typeof off === 'function') off() }
          }, 'session-trash: archive watch')
        })

        // 1. Значок для пункта меню.
        ctx.effect(() => ctx.slots.inject('contextMenu.icon', () => ctx.slots.register(
          { name: 'contextMenu.icon', key: ICON_KEY },
          () => h(TrashGlyph, { size: 14 }),
        )), 'session-trash: menu icon')

        // 2. Пункт контекстного меню архивной сессии.
        // Наблюдаем за штатным источником архива и за хранилищем меток: пункт
        // появляется только у архивных сессий и называет действие по метке.
        // Отдельный reactive inject: без сервиса меню нет, остальное работает.
        ctx.inject(['contextMenus', 'workspaces'], (menuCtx) => {
          const contextMenus = menuCtx.get('contextMenus')
          const workspaces = menuCtx.get('workspaces')
          if (contextMenus === undefined || workspaces === undefined) return
          const isArchived = (sessionId) => {
            try {
              return workspaces.list.getSnapshot().archivedSessionIds.includes(sessionId)
            } catch {
              return false
            }
          }
          ctx.effect(() => contextMenus.register({
            id: 'session-trash.mark',
            target: 'session',
            order: 650,
            observe: () => [workspaces.list, store],
            resolve(target) {
              if (!isArchived(target.sessionId)) return []
              const t = STRINGS[store.lang()]
              const marked = store.getSnapshot().marks?.[target.sessionId] !== undefined
              return [{
                id: 'toggle',
                danger: !marked,
                separatorBefore: true,
                afterContent: true,
                label: marked ? t.menuUnmark : t.menuMark,
                icon: { key: ICON_KEY },
                failureLabel: t.menuFailed,
                run: () => (marked
                  ? store.unmark(target.sessionId)
                  : store.mark(target.sessionId, target.displayTitle)),
              }]
            },
          }), 'session-trash: session menu')
        })

        // 3. Значок в строке сессии (неинтерактивный, сессию не активирует).
        ctx.effect(() => ctx.slots.inject('sidebar.session.row.trailing', () => ctx.slots.register(
          { name: 'sidebar.session.row.trailing', id: 'session-trash.marker', order: 100 },
          makeRowMarker(store),
        )), 'session-trash: row marker')

        // 4. Строка в карточке при наведении.
        ctx.effect(() => ctx.slots.inject('sidebar.session.row.hover', () => ctx.slots.register(
          { name: 'sidebar.session.row.hover', id: 'session-trash.hover', order: 100 },
          makeHoverLine(store),
        )), 'session-trash: hover line')

        // 5. Зачёркнутый заголовок: постоянно смонтированный слот со <style>.
        ctx.effect(() => ctx.slots.inject('shell.overlay', () => ctx.slots.register(
          { name: 'shell.overlay', id: 'session-trash.strike', order: 900 },
          makeStyleSeat(store),
        )), 'session-trash: strike rules')

        // 6. Страница в настройках.
        ctx.effect(() => ctx.slots.inject('settings.section', () => ctx.slots.register(
          { name: 'settings.section', id: SECTION_ID, order: 40, label: () => STRINGS[store.lang()].section },
          (props) => h(SessionTrashSection, { store, close: props.close }),
        )), 'session-trash: settings section')
      },
    }
  },
})
