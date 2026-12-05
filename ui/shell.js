/**
 * The shell around the DSH panel, for people who do not run DSH.
 *
 * The panel in client.parts/ is a browser module that DSH loads with its own
 * loader and hands four services: `locale`, `theme`, `layout` and `slots`. This
 * file provides the same four from the page itself, so the panel runs unmodified
 * in a plain browser tab.
 *
 * Order matters: react.js, react-dom.js, then this file, then client.js. The
 * panel calls window.__ModuleLoader__.load(...) at load time, so the loader has
 * to exist before client.js is parsed; the mount happens at the end of this
 * file, after the loader captured the module, so it waits for DOMContentLoaded.
 */
;(function () {
  'use strict'

  var React = window.React
  var ReactDOM = window.ReactDOM
  if (!React || !ReactDOM) throw new Error('React did not load')

  var NS = 'db-mcp'
  var ELEMENT_ID = 'root'

  /** ------------------------------------------------------------- the session
   * The address printed by `dsh-db-mcp ui` carries a ticket in the URL fragment.
   * A fragment never leaves the browser, so it is not in any server or proxy log
   * — but it IS in the address bar, so it is exchanged for a session token (kept
   * in memory, one per origin) and then wiped from the address bar. The ticket
   * itself stays good until it expires, so the same printed address can be opened
   * again in another tab while it lasts.
   *
   * The token goes on every API request as a header, never as a cookie: cookies
   * for 127.0.0.1 are not separated by port, so another localhost service would
   * be sent them.
   *
   * localStorage is per origin (port included), so a reload of this same tab
   * finds its own token again; a token from an earlier run is worthless and the
   * first 401 clears it.
   */
  var API_PREFIX = '/plugins/db-mcp/api'
  var SESSION_PATH = '/ui/session'
  var SESSION_HEADER = 'x-db-mcp-token'
  var STORAGE_KEY = 'db-mcp-ui-token'
  var session = { token: null, ready: null }

  function ticketFromHash() {
    var hash = String(window.location.hash || '')
    if (hash.charAt(0) === '#') hash = hash.slice(1)
    var match = /(?:^|&)t=([^&]+)/.exec(hash)
    return match ? decodeURIComponent(match[1]) : null
  }

  function clearHash() {
    try {
      window.history.replaceState(null, '', window.location.pathname + window.location.search)
    } catch (error) {
      window.location.hash = ''
    }
  }

  function storedToken() {
    try {
      return window.localStorage.getItem(STORAGE_KEY)
    } catch (error) {
      return null
    }
  }

  function rememberToken(value) {
    try {
      if (value) window.localStorage.setItem(STORAGE_KEY, value)
      else window.localStorage.removeItem(STORAGE_KEY)
    } catch (error) {
      /* Private mode: the token still works for this page's lifetime. */
    }
  }

  function exchange(ticket) {
    return fetch(SESSION_PATH, {
      method: 'POST',
      headers: { 'content-type': 'application/json', accept: 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ ticket: ticket }),
    }).then(function (response) {
      return response.json().then(function (body) {
        if (!response.ok || !body || !body.token) {
          throw new Error((body && body.error) || 'the start link was refused')
        }
        return body.token
      })
    })
  }

  /** Resolves once there is a token, or rejects with a sentence for the page. */
  function startSession() {
    if (session.ready) return session.ready
    session.ready = new Promise(function (resolve, reject) {
      var ticket = ticketFromHash()
      if (ticket) {
        /* Wipe it before the network round trip, so a failure does not leave the
           ticket sitting in the address bar for a screenshot to keep. The server
           still accepts the same ticket from another tab; this copy is just gone
           from this one. */
        clearHash()
        exchange(ticket).then(
          function (token) {
            session.token = token
            rememberToken(token)
            resolve(token)
          },
          reject,
        )
        return
      }
      var saved = storedToken()
      if (saved) {
        session.token = saved
        resolve(saved)
        return
      }
      reject(new Error('no start link: run `dsh-db-mcp ui` and open the address it prints'))
    })
    return session.ready
  }

  /* One wrapper for the whole page: the panel's apiGet/apiPost build their own
     requests and must not each know about the token. Installed before client.js
     is parsed, so no request can slip out unauthenticated. */
  var nativeFetch = window.fetch.bind(window)
  window.fetch = function (input, init) {
    var request = init || {}
    var url = typeof input === 'string' ? input : input && input.url
    var path = ''

    try {
      path = new URL(url, window.location.origin).pathname
    } catch (error) {
      path = ''
    }

    var isSession = path === SESSION_PATH
    if (!isSession && path.indexOf(API_PREFIX) === 0) {
      var headers = new Headers(request.headers || {})
      if (session.token) headers.set(SESSION_HEADER, session.token)
      request = Object.assign({}, request, { headers: headers })
    }

    var sent = nativeFetch(input, request)

    if (!isSession && path.indexOf(API_PREFIX) === 0) {
      return sent.then(function (response) {
        if (response.status === 401) {
          /* The token is no longer the one this server knows. Say so once rather
             than letting every card show "HTTP 401". */
          session.token = null
          rememberToken(null)
          showSessionProblem(
            'the session expired: this page was started by an earlier `dsh-db-mcp ui`. ' +
              'Restart it and open the new address.',
          )
        }
        return response
      })
    }
    return sent
  }

  function showSessionProblem(message) {
    var root = document.getElementById(ELEMENT_ID)
    if (!root) return
    if (root.querySelector('[data-dbmcp-session-error]')) return
    var box = document.createElement('div')
    box.setAttribute('data-dbmcp-session-error', '')
    box.style.cssText =
      'margin:24px;padding:16px 18px;border:1px solid #d54444;border-radius:8px;' +
      'font:13px/1.6 ui-monospace,Consolas,monospace;color:#d54444;white-space:pre-wrap'
    box.textContent = 'dsh-db-mcp: ' + message
    root.appendChild(box)
  }

  /** ------------------------------------------------------------------ locale
   * The panel calls locale.bind(NS) to get `t`, and subscribes for language
   * switches. Registration arrives from apply() through ctx.effect, so the
   * dictionaries are stored here and the subscribers are told when one lands.
   */
  var dictionaries = { en: {}, zh: {} }
  var localeSubs = new Set()
  var localeRevision = 0
  var language = /^zh\b/i.test(navigator.language || '') ? 'zh' : 'en'

  var locale = {
    get language() {
      return language
    },
    getSnapshot: function () {
      return localeRevision
    },
    subscribe: function (onChange) {
      localeSubs.add(onChange)
      return function () {
        localeSubs.delete(onChange)
      }
    },
    register: function (namespace, lang, dictionary) {
      if (namespace !== NS) return function () {}
      dictionaries[lang === 'zh' ? 'zh' : 'en'] = dictionary || {}
      localeRevision += 1
      localeSubs.forEach(function (notify) {
        notify()
      })
      return function () {}
    },
    bind: function (namespace) {
      return function (key) {
        var table = dictionaries[language] || {}
        var fallback = dictionaries.en || {}
        var value = table[key]
        if (value === undefined) value = fallback[key]
        return value === undefined ? key : value
      }
    },
  }

  /** ------------------------------------------------------------------- theme
   * theme.getTheme() returns the active palette; the panel derives solid
   * surfaces from `active.tokens` and re-renders when `subscribe` fires. The
   * shell changes the palette when the system preference does.
   */
  var themeSubs = new Set()
  var systemDark =
    window.matchMedia &&
    window.matchMedia('(prefers-color-scheme: dark)').matches
  var themeRevision = 1

  var LIGHT = {
    '--dsw-alias-bg-base': '#ffffff',
    '--dsw-alias-bg-layer-1': '#f7f8fa',
    '--dsw-alias-bg-layer-2': '#eef0f4',
    '--dsw-alias-label-primary': '#1a1a1e',
    '--dsw-alias-label-secondary': '#5b5b66',
    '--dsw-alias-text-secondary': '#5b5b66',
    '--dsw-alias-border-l1': '#e2e4e9',
    '--dsw-alias-border-l2': '#d3d6dd',
    '--dsw-alias-border-color-secondary': '#d3d6dd',
    '--dsw-alias-brand-primary': '#247bbf',
    '--dsw-alias-state-success-primary': '#269e5c',
    '--dsw-alias-state-warn-primary': '#bf8014',
    '--dsw-alias-state-error-primary': '#d54444',
    '--dsw-alias-state-idle-primary': '#9a9aa6',
    '--dsw-alias-font-mono':
      'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
  }

  var DARK = {
    '--dsw-alias-bg-base': '#16171a',
    '--dsw-alias-bg-layer-1': '#1d1f23',
    '--dsw-alias-bg-layer-2': '#24272c',
    '--dsw-alias-label-primary': '#e8e8ec',
    '--dsw-alias-label-secondary': '#a2a3ad',
    '--dsw-alias-text-secondary': '#a2a3ad',
    '--dsw-alias-border-l1': '#2f3238',
    '--dsw-alias-border-l2': '#3b3f46',
    '--dsw-alias-border-color-secondary': '#3b3f46',
    '--dsw-alias-brand-primary': '#4a9ede',
    '--dsw-alias-state-success-primary': '#3fb873',
    '--dsw-alias-state-warn-primary': '#d9a13c',
    '--dsw-alias-state-error-primary': '#e46565',
    '--dsw-alias-state-idle-primary': '#6b6c78',
    '--dsw-alias-font-mono':
      'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
  }

  var theme = {
    subscribe: function (onChange) {
      themeSubs.add(onChange)
      return function () {
        themeSubs.delete(onChange)
      }
    },
    getTheme: function () {
      return {
        revision: themeRevision,
        preference: systemDark ? 'dark' : 'light',
        active: {
          colorScheme: systemDark ? 'dark' : 'light',
          tokens: systemDark ? DARK : LIGHT,
        },
      }
    },
  }

  if (window.matchMedia) {
    var query = window.matchMedia('(prefers-color-scheme: dark)')
    var onScheme = function (event) {
      systemDark = event.matches
      themeRevision += 1
      applyDocumentTheme()
      themeSubs.forEach(function (notify) {
        notify()
      })
    }
    if (typeof query.addEventListener === 'function')
      query.addEventListener('change', onScheme)
    else if (typeof query.addListener === 'function') query.addListener(onScheme)
  }

  /** The page's own paint: the panel styles its subtree, but the margin around
   *  it and the scrollbar belong to the document. */
  function applyDocumentTheme() {
    var tokens = systemDark ? DARK : LIGHT
    var root = document.documentElement
    root.style.colorScheme = systemDark ? 'dark' : 'light'
    Object.keys(tokens).forEach(function (name) {
      root.style.setProperty(name, tokens[name])
    })
  }

  /** ------------------------------------------------------------------ layout
   * DSH's shell owns a chat beside the panel; here the panel IS the page, so
   * "back to chat" has nowhere to go. selectPanel is kept as a no-op so the
   * button does not throw; the prototype report lists it as a change to hide.
   */
  var layout = {
    selectPanel: function () {},
  }

  /** ------------------------------------------------------------------- slots
   * apply() registers the panel into slots; the shell renders whatever lands in
   * "main". Registration is synchronous inside apply(), which runs on mount.
   */
  var registered = {}
  var slots = {
    inject: function (name, factory) {
      return factory()
    },
    register: function (descriptor, component) {
      var name = (descriptor && descriptor.name) || 'main'
      registered[name] = { descriptor: descriptor, component: component }
      return function () {
        delete registered[name]
      }
    },
  }

  /** ctx is the shape apply(ctx) expects: the four services, effect(), on(). */
  var cleanups = []
  var ctx = {
    locale: locale,
    theme: theme,
    layout: layout,
    slots: slots,
    effect: function (factory) {
      var dispose = factory()
      if (typeof dispose === 'function') cleanups.push(dispose)
      return dispose
    },
    on: function () {
      return function () {}
    },
  }

  /** --------------------------------------------------------------- the loader
   * Same contract DSH uses: load({ id, factory }) and hand the factory a
   * require that answers 'react'. The module is captured, not mounted yet.
   */
  var captured = null
  window.__ModuleLoader__ = {
    load: function (module) {
      captured = module
    },
  }
  window.require = function (id) {
    if (id === 'react') return React
    throw new Error('unexpected require: ' + id)
  }

  /** ------------------------------------------------------------------- mount */
  function mount() {
    if (!captured) throw new Error('client.js did not register a module')
    var mod = captured.factory(window.require)
    if (mod && typeof mod.apply === 'function') mod.apply(ctx)
    var main = registered.main
    if (!main) throw new Error('the panel did not register a "main" slot')
    var root = document.getElementById(ELEMENT_ID)
    ReactDOM.createRoot(root).render(React.createElement(main.component))
  }

  /* The panel's first act is GET /health, so the token has to exist before it is
     rendered: mounting first would paint a page full of 401s and then have to
     undo them. The session is therefore resolved first, and a refusal is shown
     instead of the panel — never silently retried. */
  function boot() {
    return startSession().then(
      function () {
        mount()
      },
      function (error) {
        reportStartupError(error)
        throw error
      },
    )
  }

  applyDocumentTheme()

  function begin() {
    try {
      boot().catch(function () {})
    } catch (error) {
      reportStartupError(error)
    }
  }

  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', begin)
  else begin()

  /** A blank page is the worst failure mode: say what broke, on the page. */
  function reportStartupError(error) {
    var root = document.getElementById(ELEMENT_ID)
    if (!root) return
    var pre = document.createElement('pre')
    pre.setAttribute('data-dbmcp-startup-error', '')
    pre.style.cssText = 'padding:24px;font:13px/1.5 monospace;color:#d54444;white-space:pre-wrap'
    pre.textContent = 'dsh-db-mcp: the page could not start.\n\n' + String((error && error.stack) || error)
    root.appendChild(pre)
  }
})()
