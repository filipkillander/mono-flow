import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

const root = new URL('..', import.meta.url)
const manifest = JSON.parse(fs.readFileSync(new URL('dashboard/manifest.json', root), 'utf8'))
const source = fs.readFileSync(new URL('dashboard/plugin.js', root), 'utf8')
const registrations = []
const context = {
  window: {
    __HERMES_PLUGINS__: {
      register(name, component) { registrations.push({ name, component }) },
    },
  },
}
vm.runInNewContext(source, context)

assert.equal(manifest.name, 'mono-flow')
assert.equal(manifest.label, "Mono-flow")
assert.equal(manifest.tab.hidden, true)
assert.equal(manifest.api, 'plugin_api.py')
assert.equal(registrations.length, 1)
assert.equal(registrations[0].name, manifest.name)
assert.equal(registrations[0].component(), null)
