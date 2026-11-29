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

  applyDocumentTheme()

  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', function () {
      try {
        mount()
      } catch (error) {
        reportStartupError(error)
      }
    })
  else
    try {
      mount()
    } catch (error) {
      reportStartupError(error)
    }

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
