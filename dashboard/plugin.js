/* Hidden backend-only registration. The native UI lives in Hermes Desktop. */
(function registerBackend() {
  const registry = window.__HERMES_PLUGINS__
  if (!registry || typeof registry.register !== 'function') {
    throw new Error('Hermes dashboard plugin registry is unavailable')
  }
  registry.register('mono-flow', function BackendOnly() {
    return null
  })
})()
