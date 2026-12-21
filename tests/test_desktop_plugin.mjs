import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

const pluginUrl = new URL('../desktop/plugin.js', import.meta.url)
const source = fs.readFileSync(pluginUrl, 'utf8')
const context = vm.createContext({ console })
const contributions = []
const stored = new Map([['floating-enabled', true]])

function synthetic(identifier, names, initialize) {
  return new vm.SyntheticModule(names, function () { initialize(this) }, { context, identifier })
}

const sdk = synthetic('sdk', [
  'host', 'Codicon', 'ROUTES_AREA', 'SIDEBAR_NAV_AREA', 'STATUSBAR_AREAS', 'PANES_AREA', 'useQuery',
], module => {
  module.setExport('host', { navigate() {} })
  module.setExport('Codicon', function Codicon() {})
  module.setExport('ROUTES_AREA', 'routes')
  module.setExport('SIDEBAR_NAV_AREA', 'sidebar')
  module.setExport('STATUSBAR_AREAS', { right: 'status-right' })
  module.setExport('PANES_AREA', 'panes')
  module.setExport('useQuery', () => ({ data: { ok: true }, isLoading: false, error: null }))
})
const react = synthetic('react', ['useEffect', 'useState', 'useRef'], module => {
  module.setExport('useEffect', () => {})
  module.setExport('useState', initial => [initial, () => {}])
  module.setExport('useRef', initial => ({ current: initial }))
})
const runtime = synthetic('jsx-runtime', ['jsx', 'jsxs'], module => {
  const jsx = (type, props, key) => ({ type, props: props || {}, key })
  module.setExport('jsx', jsx)
  module.setExport('jsxs', jsx)
})

const pluginModule = new vm.SourceTextModule(source, { context, identifier: pluginUrl.href })
await pluginModule.link(specifier => {
  if (specifier === '@hermes/plugin-sdk') return sdk
  if (specifier === 'react') return react
  if (specifier === 'react/jsx-runtime') return runtime
  throw new Error(`unexpected import: ${specifier}`)
})
await pluginModule.evaluate()

const plugin = pluginModule.namespace.default
assert.equal(plugin.id, 'mono-flow')
assert.equal(plugin.name, "Mono-flow")
assert.equal(plugin.defaultEnabled, true)
plugin.register({
  registerMany(items) { contributions.push(...items) },
  register(item) { contributions.push(item); return () => {} },
  rest() { return Promise.resolve({ ok: true }) },
  storage: {
    get(key, fallback) { return stored.has(key) ? stored.get(key) : fallback },
    set(key, value) { stored.set(key, value) },
  },
  onDispose() {},
})

const route = contributions.find(item => item.id === 'route')
const sidebar = contributions.find(item => item.id === 'sidebar-nav')
assert.ok(route)
assert.ok(sidebar)
assert.equal(route.data.path, '/mono-flow')
assert.equal(sidebar.data.path, '/mono-flow')
assert.ok(route.data.path.startsWith('/'))
assert.equal(Boolean(contributions.find(item => item.id === 'statusbar')), false)
assert.equal(Boolean(contributions.find(item => item.id === 'floating')), false)
if (false) {
  const pane = contributions.find(item => item.id === 'floating')
  assert.equal(pane.area, 'panes')
  assert.equal(pane.data.placement, 'floating')
}

const pageRoot = route.render()
const page = pageRoot.type(pageRoot.props)
const text = JSON.stringify(page)
assert.ok(text.includes("Mono-flow"))
assert.doesNotMatch(source, /\{\{[A-Z_]+\}\}/)

// The background is rendered as structure, not a wall of text. This part tests
// the parser directly: the same contract the desktop card shows.
const { contextBlocks, contextPreview } = pluginModule.namespace.__internals
const parsed = contextBlocks([
  'Friday 11 December. No new goal is set.',
  '',
  'Left from before:',
  '- Take care of the court hearing.',
  '• Retorque the wheel bolts to 120 Nm.',
  '',
  '1. Check the 14:00 meeting.',
  '2. Prep for vocals.',
].join('\n'))
assert.equal(parsed.length, 4, 'paragraph, lead, bullet list and numbered list')
assert.equal(parsed[0].kind, 'p')
assert.equal(parsed[0].text, 'Friday 11 December. No new goal is set.')
assert.equal(parsed[1].kind, 'lead')
assert.equal(parsed[1].text, 'Left from before:')
assert.equal(parsed[2].kind, 'ul')
assert.equal(JSON.stringify(parsed[2].items), JSON.stringify(['Take care of the court hearing.', 'Retorque the wheel bolts to 120 Nm.']))
assert.equal(parsed[3].kind, 'ol')
assert.equal(parsed[3].items.length, 2)

// A list is capped at five items in the preview, and a lead-in must
// never stand alone without the items it introduces.
const previewBlocks = contextBlocks([
  'x'.repeat(200),
  'Left from before:',
  '- one', '- two', '- three', '- four', '- five', '- six', '- seven', '- eight',
].join('\n'))
const preview = contextPreview(previewBlocks, 320, 5)
assert.equal(preview.truncated, true)
assert.equal(preview.shown.length, 3, 'paragraph, lead and the list')
assert.equal(preview.shown[0].kind, 'p')
assert.equal(preview.shown[1].kind, 'lead')
assert.equal(preview.shown[2].kind, 'ul')
assert.equal(preview.shown[2].items.length, 5, 'at most five points in the preview')
assert.equal(preview.shown[2].hidden, 3, 'the rest is counted, not shown')

// A short background does not collapse and gets no "show more".
const short = contextPreview(contextBlocks('Just one line.\n- one item'), 320, 5)
assert.equal(short.truncated, false)
assert.equal(short.shown.length, 2)

// Blocks become real elements: a list becomes <ul> with <li>, not a string.
const { contextBlockNode } = pluginModule.namespace.__internals
const ul = contextBlockNode({ kind: 'ul', items: ['one', 'two'] }, 0)
assert.equal(ul.type, 'ul')
assert.equal(ul.props.children.length, 2)
assert.equal(ul.props.children[0].type, 'li')
assert.equal(ul.props.style.listStyleType, 'disc')
const leadNode = contextBlockNode({ kind: 'lead', text: 'Left from before:' }, 1)
assert.equal(leadNode.type, 'div')
assert.equal(leadNode.props.style.fontWeight, 650)
const cutNode = contextBlockNode({ kind: 'ul', items: ['one'], hidden: 3 }, 2)
assert.equal(cutNode.type, 'div')
assert.equal(cutNode.props.children[1].props.children, '… 3 more items')

const internals = pluginModule.namespace.__internals
assert.equal(internals.nextCardIndex(-1, 3, 1), 0)
assert.equal(internals.nextCardIndex(-1, 3, -1), 2)
assert.equal(internals.nextCardIndex(2, 3, 1), 0)
assert.equal(internals.nextCardIndex(0, 3, -1), 2)
assert.equal(internals.nextCardIndex(0, 0, 1), -1)

// A closed card is out of every queue: it must not keep reading as a live
// delivery failure in the answered list.
assert.equal(internals.deliveryState({ delivery_state: 'undeliverable' }), 'undeliverable')
assert.equal(
  internals.deliveryState({ delivery_state: 'undeliverable', closed_at: 1796642000 }),
  'closed'
)
assert.equal(internals.deliveryState({ delivery_state: 'delivered', closed_at: 1 }), 'closed')
assert.equal(internals.deliveryState({}), 'none')
assert.equal(internals.deliveryState(null), 'none')

// The first list is never hidden behind the background toggle, even when the
// opening paragraph already spent the preview budget.
const firstListPreview = contextPreview(
  contextBlocks('x'.repeat(400) + '\n- one\n- two'),
  320,
  5
)
assert.equal(firstListPreview.shown.length, 2)
assert.equal(firstListPreview.shown[1].kind, 'ul')
assert.equal(firstListPreview.shown[1].items.length, 2)
assert.equal(firstListPreview.truncated, false, 'nothing is hidden when only the first list follows')

const firstListWithTail = contextPreview(
  contextBlocks('x'.repeat(400) + '\n- one\n- two\n\nTail paragraph.'),
  320,
  5
)
assert.equal(firstListWithTail.shown.length, 2)
assert.equal(firstListWithTail.shown[1].kind, 'ul')
assert.equal(firstListWithTail.truncated, true)

// Every text field renders bullets as real list rows, not a collapsed paragraph.
function findType(node, type) {
  if (!node || typeof node !== 'object') return null
  if (node.type === type) return node
  const children = node.props && node.props.children
  if (Array.isArray(children)) {
    for (const child of children) {
      const found = findType(child, type)
      if (found) return found
    }
  } else if (children && typeof children === 'object') {
    return findType(children, type)
  }
  return null
}

const { Question, StructuredText, OpenCard } = internals
const bulletQuestion = Question({ text: '- rad1\n- rad2' })
assert.equal(bulletQuestion.type, 'div')
assert.equal(bulletQuestion.props.role, 'heading')
assert.equal(bulletQuestion.props.children[0].type, 'ul')
assert.equal(bulletQuestion.props.children[0].props.children.length, 2)
assert.equal(bulletQuestion.props.children[0].props.children[0].type, 'li')
const singleQuestion = Question({ text: 'One line?' })
assert.equal(singleQuestion.type, 'h2')
assert.equal(singleQuestion.props.style.whiteSpace, 'pre-line')

const bulletDetail = StructuredText({ text: '- detail1\n- detail2', style: { fontSize: 12.5 } })
assert.equal(bulletDetail.props.children[0].type, 'ul')
assert.equal(bulletDetail.props.children[0].props.children.length, 2)

const tree = OpenCard({
  card: {
    id: 'c-test',
    question: '- question one\n- question two',
    context: 'Context',
    options: [{ label: 'Option', detail: '- detail1\n- detail2', recommended: true }],
    recommended: 'Option',
    recommendation_reason: 'why',
  },
  onAnswer() {},
  busy: false,
  focused: false,
  onFocus() {},
  register() {},
})
const detailNode = findType(tree, StructuredText)
assert.ok(detailNode, 'option detail uses the structured renderer')
const detailRendered = StructuredText(detailNode.props)
assert.equal(detailRendered.props.children[0].type, 'ul')
assert.equal(detailRendered.props.children[0].props.children.length, 2)

// The dismiss button sits on the same row as Send and throws the card away in
// one click, so stale cards never need an answer to leave the flow.
let dismissedId = ''
const dismissTree = OpenCard({
  card: { id: 'c-stale', question: 'Stale?', context: 'Context', options: [] },
  onAnswer() {},
  onDismiss(id) { dismissedId = id },
  busy: false,
  focused: false,
  onFocus() {},
  register() {},
})
function findKey(node, key) {
  if (!node || typeof node !== 'object') return null
  if (node.props && node.props.key === key) return node
  const children = node.props && node.props.children
  if (Array.isArray(children)) {
    for (const child of children) {
      const found = findKey(child, key)
      if (found) return found
    }
  } else if (children && typeof children === 'object') {
    return findKey(children, key)
  }
  return null
}
const actionsRow = findKey(dismissTree, 'actions')
assert.ok(actionsRow, 'the answer row renders')
const rowChildren = actionsRow.props.children
const sendButton = rowChildren.find(child => child && child.props && child.props.key === 'send')
const dismissButton = rowChildren.find(child => child && child.props && child.props.key === 'dismiss')
assert.ok(sendButton, 'the send button is on the row')
assert.ok(dismissButton, 'the dismiss button is on the same row as send')
assert.equal(dismissButton.props['aria-label'], 'Dismiss card')
dismissButton.props.onClick({ stopPropagation() {} })
assert.equal(dismissedId, 'c-stale', 'clicking X dismisses the card without an answer')
