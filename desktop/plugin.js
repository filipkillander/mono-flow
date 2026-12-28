/**
 * Mono-flow — one flow for everything waiting on you.
 *
 * Cards are created by agents, workers and channels via the mono-flow CLI.
 * Each card carries agent, profile and session. When the user answers here,
 * the backend writes the answer back to the session with a deterministic
 * heartbeat — no agent has to sit and poll.
 *
 *   /mono-flow   full page
 *   sidebar      navigation to the same route
 */

import {
  host,
  Codicon,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  useQuery,
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState } from 'react'

const ID = 'mono-flow'
const ROUTE_PATH = '/mono-flow'
let _ctx = null

const T = {
  primary: 'var(--ui-text-primary, #e6edf3)',
  secondary: 'var(--ui-text-secondary, #a8b3bf)',
  tertiary: 'var(--ui-text-tertiary, #7d8792)',
  stroke: 'var(--ui-stroke-secondary, rgba(127,127,127,0.22))',
  strokeStrong: 'var(--ui-stroke-primary, rgba(127,127,127,0.36))',
  accent: 'var(--ui-accent, #f0883e)',
  green: 'var(--ui-success, #3fb950)',
  red: 'var(--ui-danger, #f85149)',
  amber: 'var(--ui-warning, #d29922)',
  surface: 'var(--ui-bg-secondary, rgba(127,127,127,0.06))',
  surfaceHover: 'var(--ui-bg-hover, rgba(127,127,127,0.12))',
}

const PRIORITY = [
  { label: '', color: T.strokeStrong },
  { label: 'Low', color: T.tertiary },
  { label: 'Normal', color: T.accent },
  { label: 'High', color: T.red },
]

function el(type, props, children) {
  const next = { ...(props || {}) }
  if (children !== undefined) next.children = children
  return jsx(type, next)
}

async function api(path, options) {
  if (_ctx && typeof _ctx.rest === 'function') return _ctx.rest(path, options)
  const response = await fetch('/api/plugins/mono-flow' + path, {
    method: (options && options.method) || 'GET',
    headers: { 'Content-Type': 'application/json' },
    body: options && options.body !== undefined ? JSON.stringify(options.body) : undefined,
  })
  if (!response.ok) throw new Error('API ' + path + ': ' + response.status)
  return response.json()
}

function useFlow() {
  return useQuery({
    queryKey: [ID, 'flow'],
    queryFn: () => api('/flow'),
    refetchInterval: 4000,
    staleTime: 1000,
    retry: 1,
  })
}

function initials(value) {
  const text = String(value || '?').replace(/^@/, '')
  return text.slice(0, 2).toUpperCase()
}

function nextCardIndex(current, length, delta) {
  if (!length) return -1
  if (current < 0) return delta > 0 ? 0 : length - 1
  return (current + delta + length) % length
}

function statusLabel(card) {
  if (card.status === 'answered') return 'Answered'
  if (card.status === 'parked') return 'Parked'
  if (card.status === 'dismissed') return 'Closed'
  return 'Waiting'
}

function deliveryState(card) {
  const state = (card && card.delivery_state) || 'none'
  // A closed card is out of every queue, so it never reads as a live problem.
  if (card && card.closed_at) return 'closed'
  return state
}

function DeliveryBadge({ card }) {
  const state = deliveryState(card)
  if (state === 'closed') {
    return el('span', {
      style: { ...badge, color: T.tertiary, borderColor: T.stroke },
      title: card.close_reason || 'The card is closed without a delivery',
    }, [
      el(Codicon, { key: 'i', name: 'archive', size: '0.72rem' }),
      'Closed',
    ])
  }
  if (state === 'delivered') {
    return el('span', { style: { ...badge, color: T.green, borderColor: 'color-mix(in srgb, ' + T.green + ' 45%, transparent)' }, title: card.delivered_shown || '' }, [
      el(Codicon, { key: 'i', name: 'check', size: '0.72rem' }),
      'Pinged',
    ])
  }
  if (state === 'pending' || state === 'delivering') {
    return el('span', { style: { ...badge, color: T.amber, borderColor: 'color-mix(in srgb, ' + T.amber + ' 45%, transparent)' } }, [
      el(Codicon, { key: 'i', name: 'broadcast', size: '0.72rem' }),
      state === 'delivering' ? 'Pinging now' : 'Pinging soon',
    ])
  }
  if (state === 'admitted') {
    // Ack, not a receipt: the prompt is in the session but the agent has not answered yet.
    return el('span', {
      style: { ...badge, color: T.secondary, borderColor: T.strokeStrong },
      title: 'The session has received the answer. It counts as delivered only when the agent has answered in the chat.',
    }, [
      el(Codicon, { key: 'i', name: 'clock', size: '0.72rem' }),
      'Received',
    ])
  }
  if (state === 'rejected') {
    return el('span', {
      style: { ...badge, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' },
      title: card.delivery_error || 'The session rejected the answer and never ran it',
    }, [
      el(Codicon, { key: 'i', name: 'error', size: '0.72rem' }),
      'Rejected',
    ])
  }
  if (state === 'unconfirmed') {
    return el('span', {
      style: { ...badge, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' },
      title: card.delivery_error || 'The session never confirmed the answer; review in audit',
    }, [
      el(Codicon, { key: 'i', name: 'warning', size: '0.72rem' }),
      'Unconfirmed',
    ])
  }
  if (state === 'unknown') {
    return el('span', {
      style: { ...badge, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' },
      title: card.delivery_error || 'The outcome is unknown: the answer may already have reached the session and is not resent automatically',
    }, [
      el(Codicon, { key: 'i', name: 'question', size: '0.72rem' }),
      'Outcome unknown',
    ])
  }
  if (state === 'undeliverable') {
    return el('span', {
      style: { ...badge, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' },
      title: card.delivery_error || 'The card session has ended and cannot receive the answer',
    }, [
      el(Codicon, { key: 'i', name: 'warning', size: '0.72rem' }),
      'Answer not delivered',
    ])
  }
  if (state === 'failed') {
    return el('span', {
      style: { ...badge, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' },
      title: card.delivery_error || 'The session could not be reached',
    }, [
      el(Codicon, { key: 'i', name: 'warning', size: '0.72rem' }),
      'Ping failed',
    ])
  }
  return el('span', { style: { ...badge, color: T.tertiary }, title: 'The card has no session and cannot be pinged' }, [
    el(Codicon, { key: 'i', name: 'clock', size: '0.72rem' }),
    'No session',
  ])
}

function Meta({ card }) {
  const priority = PRIORITY[card.priority] || PRIORITY[0]
  return el('div', { style: meta }, [
    el('span', { key: 'avatar', style: avatar, title: card.agent || 'agent' }, initials(card.agent)),
    el('span', { key: 'agent', style: { color: T.primary, fontWeight: 650 } }, '@' + (card.agent || 'agent')),
    card.profile && card.profile !== card.agent
      ? el('span', { key: 'profile', style: { ...chip, color: T.secondary } }, card.profile)
      : null,
    card.topic ? el('span', { key: 'topic', style: { ...chip, color: T.accent, borderColor: 'color-mix(in srgb, ' + T.accent + ' 40%, transparent)' } }, card.topic) : null,
    card.priority ? el('span', { key: 'prio', style: { ...chip, color: priority.color } }, priority.label) : null,
    el('span', { key: 'spacer', style: { flex: 1 } }),
    card.session_short ? el('span', { key: 'session', style: { ...mono, color: T.tertiary }, title: card.session_id }, 'session ' + card.session_short) : null,
    el('span', { key: 'age', style: { color: T.tertiary, fontSize: 12 }, title: card.age ? card.age + ' ago' : '' }, card.shown || card.age),
  ])
}

/**
 * The background is rendered as light structure, not a wall of text: a blank line separates
 * paragraphs, `- ` or `• ` becomes a real bullet list, `1. ` a numbered list,
 * and a short line ending in a colon becomes a bold lead-in to the list after it.
 * The card's tactile boundary remains: collapsed shows only the beginning.
 */
const CONTEXT_PREVIEW_CHARS = 320
const CONTEXT_PREVIEW_ITEMS = 5
const BULLET_LINE = /^\s*[-–—•*]\s+(\S.*)$/
const ORDERED_LINE = /^\s*(\d{1,2})[.)]\s+(\S.*)$/

function contextBlocks(text) {
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n')
  const blocks = []
  let list = null
  const flush = () => {
    if (list) {
      blocks.push(list)
      list = null
    }
  }
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index].trim()
    if (!line) {
      flush()
      continue
    }
    let match = line.match(BULLET_LINE)
    if (match) {
      if (!list || list.kind !== 'ul') {
        flush()
        list = { kind: 'ul', items: [] }
      }
      list.items.push(match[1].trim())
      continue
    }
    match = line.match(ORDERED_LINE)
    if (match) {
      if (!list || list.kind !== 'ol') {
        flush()
        list = { kind: 'ol', items: [] }
      }
      list.items.push(match[2].trim())
      continue
    }
    flush()
    const lead = line.length <= 90 && line.endsWith(':')
    blocks.push({ kind: lead ? 'lead' : 'p', text: line })
  }
  flush()
  return blocks
}

function blockSize(block) {
  if (block.items) return block.items.reduce((total, item) => total + item.length + 2, 0)
  return block.text.length
}

function shortenBlock(block, maxItems) {
  if (!block.items || block.items.length <= maxItems) return block
  return { kind: block.kind, items: block.items.slice(0, maxItems), hidden: block.items.length - maxItems }
}

function contextPreview(blocks, budget, maxItems) {
  const shown = []
  let used = 0
  let truncated = false
  let listShown = false
  for (let index = 0; index < blocks.length; index += 1) {
    const block = shortenBlock(blocks[index], maxItems)
    const size = blockSize(block)
    const first = shown.length === 0
    // A lead-in must not stand alone: better a few items than a heading without
    // content.
    const afterLead = !first && shown[shown.length - 1].kind === 'lead'
    // The first list is the structure the reader needs on the card: never hide
    // it behind the toggle just because an opening paragraph used the budget.
    const firstList = Boolean(block.items) && !listShown
    if (!first && !afterLead && !firstList && used + size > budget) {
      truncated = true
      break
    }
    if (block.hidden) truncated = true
    shown.push(block)
    used += size
    if (block.items) listShown = true
  }
  if (shown.length < blocks.length) truncated = true
  return { shown, truncated }
}

function inlineNodes(text, keyPrefix) {
  const pattern = /\*\*([^*]+)\*\*/g
  const nodes = []
  let last = 0
  let match = pattern.exec(text)
  while (match) {
    if (match.index > last) nodes.push(text.slice(last, match.index))
    nodes.push(el('strong', { key: keyPrefix + '-' + nodes.length, style: { color: T.primary, fontWeight: 650 } }, match[1]))
    last = match.index + match[0].length
    match = pattern.exec(text)
  }
  if (last < text.length) nodes.push(text.slice(last))
  return nodes.length ? nodes : ['']
}

// The background's standard typography. Every text field on a card goes through
// this block renderer, so a bullet list can never collapse into a paragraph in a
// field that happens to sit outside the background (question, option detail, notice).
const CONTEXT_TEXT = { margin: 0, fontSize: 13.5, lineHeight: 1.55, color: T.secondary }
const QUESTION_TEXT = { margin: 0, fontSize: 15.5, lineHeight: 1.4, color: T.primary, fontWeight: 650, letterSpacing: '-0.01em' }

function blockNode(block, index, style) {
  const base = style || CONTEXT_TEXT
  const fontSize = base.fontSize || CONTEXT_TEXT.fontSize
  if (block.kind === 'ul' || block.kind === 'ol') {
    const listStyle = {
      margin: 0,
      padding: '0 0 0 19px',
      listStyleType: block.kind === 'ul' ? 'disc' : 'decimal',
      color: base.color || T.secondary,
      fontSize,
      lineHeight: base.lineHeight || 1.5,
    }
    const items = block.items.map((item, itemIndex) => el('li', {
      key: 'i' + itemIndex,
      style: { marginTop: itemIndex ? 4 : 0, paddingLeft: 1, whiteSpace: 'pre-line' },
    }, inlineNodes(item, 'i' + index + '-' + itemIndex)))
    if (!block.hidden) return el(block.kind, { key: 'b' + index, style: listStyle }, items)
    return el('div', { key: 'b' + index, style: { display: 'flex', flexDirection: 'column', gap: 4 } }, [
      el(block.kind, { key: 'list', style: listStyle }, items),
      el('div', { key: 'rest', style: { color: T.tertiary, fontSize: 12 } }, '… ' + block.hidden + ' more items'),
    ])
  }
  if (block.kind === 'lead') {
    return el('div', {
      key: 'b' + index,
      style: {
        margin: 0,
        fontSize: Math.max(fontSize - 1, 11.5),
        fontWeight: 650,
        color: base.color === T.secondary || !base.color ? T.primary : base.color,
        letterSpacing: '0.01em',
        whiteSpace: 'pre-line',
      },
    }, inlineNodes(block.text, 'b' + index))
  }
  // A hard line break in the field is a line, not a space: `pre-line` keeps the
  // text from ever collapsing into one paragraph.
  return el('div', {
    key: 'b' + index,
    style: { ...base, margin: 0, whiteSpace: 'pre-line' },
  }, inlineNodes(block.text, 'b' + index))
}

/** The background, as before: the same node after the shared renderer split. */
function contextBlockNode(block, index) {
  return blockNode(block, index, CONTEXT_TEXT)
}

/**
 * A text field that is not the background: the question, an option's detail, a
 * notice body. A single line renders as one line; bullets and line breaks render
 * as list rows, so `- rad1\n- rad2` becomes two bullets instead of one paragraph.
 */
function StructuredText({ text, style }) {
  const blocks = contextBlocks(text)
  if (!blocks.length) return null
  if (blocks.length === 1 && !blocks[0].items) {
    return el('div', { style: { ...style, whiteSpace: 'pre-line' } }, inlineNodes(blocks[0].text, 's'))
  }
  return el('div', { style: { display: 'flex', flexDirection: 'column', gap: 5 } },
    blocks.map((block, index) => blockNode(block, index, style)))
}

function Question({ text, style }) {
  const blocks = contextBlocks(text)
  if (!blocks.length) return null
  const box = { ...question, ...(style || {}) }
  if (blocks.length === 1 && !blocks[0].items) {
    return el('h2', { style: { ...box, whiteSpace: 'pre-line' } }, inlineNodes(blocks[0].text, 'q'))
  }
  return el('div', { role: 'heading', 'aria-level': 2, style: box },
    blocks.map((block, index) => blockNode(block, index, { ...QUESTION_TEXT, ...(style || {}) })))
}

function Context({ text }) {
  const [open, setOpen] = useState(false)
  const blocks = contextBlocks(text)
  if (!blocks.length) return null
  const preview = contextPreview(blocks, CONTEXT_PREVIEW_CHARS, CONTEXT_PREVIEW_ITEMS)
  const visible = open ? blocks : preview.shown
  return el('div', { style: { marginTop: 8, display: 'flex', flexDirection: 'column', gap: 7 } }, [
    ...visible.map((block, index) => contextBlockNode(block, index)),
    preview.truncated
      ? el('button', {
          key: 'toggle',
          type: 'button',
          onClick: () => setOpen(!open),
          style: { ...linkButton },
        }, [
          el(Codicon, { key: 'i', name: open ? 'chevron-up' : 'chevron-down', size: '0.72rem' }),
          open ? 'Show less' : 'Show full background',
        ])
      : null,
  ])
}

function OpenCard({ card, onAnswer, onDismiss, busy, focused, onFocus, register }) {
  const [choice, setChoice] = useState('')
  const [text, setText] = useState('')
  const [allowRecovery, setAllowRecovery] = useState(false)
  const options = card.options || []
  const recommended = card.recommended || ''
  const canSend = Boolean(choice || text.trim())
  const priority = PRIORITY[card.priority] || PRIORITY[0]

  function submit() {
    if (!canSend || busy) return
    onAnswer(card.id, { choice, text: text.trim(), allow_recovery: allowRecovery })
  }

  function dismiss() {
    if (busy || typeof onDismiss !== 'function') return
    onDismiss(card.id)
  }

  useEffect(() => {
    register(card.id, {
      select: index => {
        const option = options[index]
        if (option) setChoice(option.label)
      },
      submit,
    })
    return () => register(card.id, null)
  }, [card.id, choice, text, busy, options.length, onAnswer])

  return el('article', {
    'data-mono-card': card.id,
    onClick: () => onFocus(card.id),
    style: {
      ...cardStyle,
      borderLeft: '3px solid ' + (card.priority ? priority.color : T.stroke),
      outline: focused ? '2px solid ' + T.accent : 'none',
      outlineOffset: 2,
    },
  }, [
    el(Meta, { key: 'meta', card }),
    el(Question, { key: 'q', text: card.question }),
    card.image_src
      ? el('img', {
          key: 'shot',
          src: card.image_src,
          alt: card.image_alt || '',
          loading: 'lazy',
          style: {
            display: 'block',
            width: '100%',
            maxWidth: '100%',
            marginTop: 10,
            borderRadius: 10,
            border: '1px solid ' + T.stroke,
            background: T.surface,
          },
        })
      : null,
    el(Context, { key: 'ctx', text: card.context }),

    options.length
      ? el('div', { key: 'options', style: { display: 'flex', flexDirection: 'column', gap: 6, marginTop: 12 } },
          options.map((option, index) => {
            const selected = choice === option.label
            const isRecommended = option.label === recommended
            return el('button', {
              key: 'opt-' + index,
              type: 'button',
              'aria-pressed': selected,
              onClick: event => {
                setChoice(selected ? '' : option.label)
                onFocus(card.id)
                event.currentTarget.blur()
              },
              style: {
                ...optionRow,
                borderColor: selected ? T.accent : isRecommended ? 'color-mix(in srgb, ' + T.accent + ' 40%, ' + T.stroke + ')' : T.stroke,
                background: selected ? 'color-mix(in srgb, ' + T.accent + ' 12%, transparent)' : T.surface,
              },
            }, [
              el('span', {
                key: 'num',
                style: {
                  ...numberBadge,
                  color: selected ? T.accent : T.secondary,
                  borderColor: selected ? T.accent : T.strokeStrong,
                  background: selected ? 'color-mix(in srgb, ' + T.accent + ' 14%, transparent)' : 'transparent',
                },
              }, String(index + 1)),
              el('span', { key: 'body', style: { display: 'flex', flexDirection: 'column', minWidth: 0, gap: 2, flex: '1 1 auto' } }, [
                el('span', { key: 'label', style: { color: T.primary, fontWeight: 600, fontSize: 14, whiteSpace: 'pre-line' } }, option.label),
                option.detail
                  ? el(StructuredText, {
                      key: 'detail',
                      text: option.detail,
                      style: { color: T.secondary, fontSize: 12.5, lineHeight: 1.4 },
                    })
                  : null,
              ]),
              isRecommended
                ? el('span', { key: 'rec', style: { ...badge, marginLeft: 'auto', color: T.accent, borderColor: 'color-mix(in srgb, ' + T.accent + ' 45%, transparent)' } }, 'Recommended')
                : null,
            ])
          })
        )
      : null,

    card.single_reason
      ? el('div', { key: 'single', style: note }, [
          el(Codicon, { key: 'i', name: 'info', size: '0.8rem' }),
          el(StructuredText, {
            key: 't',
            text: card.single_reason,
            style: { margin: 0, fontSize: 12.5, lineHeight: 1.45, color: T.secondary },
          }),
        ])
      : null,

    recommended && card.recommendation_reason
      ? el('div', { key: 'why', style: { ...note, color: T.secondary, borderColor: 'color-mix(in srgb, ' + T.accent + ' 30%, ' + T.stroke + ')' } }, [
          el(Codicon, { key: 'i', name: 'lightbulb', size: '0.8rem' }),
          el(StructuredText, {
            key: 't',
            text: card.recommendation_reason,
            style: { margin: 0, fontSize: 12.5, lineHeight: 1.45, color: T.secondary },
          }),
        ])
      : null,

    el('textarea', {
      key: 'free',
      value: text,
      rows: 2,
      placeholder: 'Free-text answer — always possible. Write freely if the options are not enough.',
      onChange: event => setText(event.target.value),
      onKeyDown: event => {
        if (event.key === 'Escape') {
          event.preventDefault()
          event.currentTarget.blur()
          onFocus(card.id)
          return
        }
        if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
          event.preventDefault()
          submit()
        }
      },
      style: textarea,
    }),

    el('label', {
      key: 'recovery',
      title: 'A recovery run starts a new Hermes turn and costs tokens. Leave this off to keep the answer in the flow only.',
      style: {
        display: 'flex',
        alignItems: 'center',
        gap: 6,
        marginTop: 8,
        color: T.secondary,
        fontSize: 12,
        cursor: 'pointer',
      },
    }, [
      el('input', {
        key: 'check',
        type: 'checkbox',
        checked: allowRecovery,
        onChange: event => setAllowRecovery(Boolean(event.target.checked)),
      }),
      'If the session has ended, allow a new run to deliver the answer (billable turn)',
    ]),

    el('div', { key: 'actions', style: { display: 'flex', alignItems: 'center', gap: 8, marginTop: 8, flexWrap: 'wrap' } }, [
      el('button', {
        key: 'send',
        type: 'button',
        disabled: !canSend || busy,
        onClick: submit,
        style: {
          ...primaryButton,
          opacity: !canSend || busy ? 0.45 : 1,
          cursor: !canSend || busy ? 'default' : 'pointer',
        },
      }, [
        el(Codicon, { key: 'i', name: busy ? 'sync' : 'send', size: '0.8rem' }),
        busy ? 'Sending…' : 'Send answer',
      ]),
      el('button', {
        key: 'dismiss',
        type: 'button',
        'aria-label': 'Dismiss card',
        title: 'Dismiss card — throws it away without an answer',
        disabled: busy,
        onClick: event => {
          event.stopPropagation()
          dismiss()
        },
        style: {
          ...iconButton,
          opacity: busy ? 0.45 : 1,
          cursor: busy ? 'default' : 'pointer',
        },
      }, el(Codicon, { key: 'i', name: busy ? 'sync' : 'close', size: '0.85rem' })),
      choice ? el('span', { key: 'chosen', style: { color: T.tertiary, fontSize: 12 } }, 'Selected: ' + choice) : null,
      el('span', { key: 'hint', style: { marginLeft: 'auto', color: T.tertiary, fontSize: 11.5 } }, '⌘↵ sends'),
    ]),
  ])
}

function AnsweredCard({ card }) {
  return el('article', { style: { ...cardStyle, opacity: 0.82 } }, [
    el(Meta, { key: 'meta', card }),
    el(Question, { key: 'q', text: card.question, style: { ...question, fontSize: 14.5, color: T.secondary } }),
    el('div', { key: 'answer', style: answerBox }, [
      el(Codicon, { key: 'i', name: 'check', size: '0.85rem', style: { color: T.green } }),
      el('div', { key: 'body', style: { display: 'flex', flexDirection: 'column', gap: 2, minWidth: 0 } }, [
        el('span', { key: 'k', style: { fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.08em', color: T.tertiary } }, 'Answer'),
        el('span', { key: 'v', style: { color: T.primary, fontSize: 13.5, whiteSpace: 'pre-wrap' } }, card.answer || '—'),
      ]),
      el('span', { key: 'spacer', style: { flex: 1 } }),
      el(DeliveryBadge, { key: 'delivery', card }),
    ]),
    card.answered_shown ? el('div', { key: 'time', style: { color: T.tertiary, fontSize: 11.5, marginTop: 6 } }, 'Answered ' + card.answered_shown) : null,
  ])
}

function ParkedCard({ card }) {
  return el('article', { style: { ...cardStyle, opacity: 0.7 } }, [
    el(Meta, { key: 'meta', card }),
    el(Question, { key: 'q', text: card.question, style: { fontSize: 14, color: T.secondary } }),
    el('div', { key: 'state', style: { color: T.tertiary, fontSize: 12, marginTop: 6 } }, 'Parked — stays in the flow without pinging.'),
  ])
}

function Skeleton() {
  return el('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
    [0, 1, 2].map(index => el('div', {
      key: 'sk-' + index,
      style: { ...cardStyle, height: 92, opacity: 0.5, background: T.surface },
    })))
}

const SEVERITY = {
  info: { label: 'Info', color: T.secondary },
  warning: { label: 'Warning', color: T.amber },
  critical: { label: 'Critical', color: T.red },
}

function NoticeCard({ notice, onRead, busy }) {
  const tone = SEVERITY[notice.severity] || SEVERITY.info
  const unread = notice.unread !== false && !notice.read_at
  return el('article', {
    style: {
      ...cardStyle,
      borderLeft: '3px solid ' + tone.color,
      opacity: unread ? 1 : 0.62,
    },
  }, [
    el('div', { key: 'top', style: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', fontSize: 12, color: T.tertiary } }, [
      el('span', { key: 'sev', style: { ...pill, color: tone.color, borderColor: 'color-mix(in srgb, ' + tone.color + ' 45%, transparent)' } }, tone.label),
      el('span', { key: 'src', style: { color: T.secondary } }, notice.source || 'notice'),
      el('span', { key: 'dot', style: { opacity: 0.6 } }, '·'),
      el('span', { key: 'time', title: notice.shown }, notice.age),
      unread ? el('span', { key: 'new', style: { ...pill, color: T.accent, borderColor: 'color-mix(in srgb, ' + T.accent + ' 45%, transparent)' } }, 'New') : null,
      unread
        ? el('button', {
            key: 'read',
            type: 'button',
            disabled: busy,
            onClick: () => onRead(notice.id),
            style: { ...tabButton, marginLeft: 'auto', color: T.secondary, borderColor: T.stroke },
          }, busy ? 'Saving…' : 'Mark as read')
        : null,
    ]),
    el('h2', { key: 'title', style: { margin: '9px 0 0', fontSize: 15.5, lineHeight: 1.35, fontWeight: 650, color: T.primary, letterSpacing: '-0.01em', whiteSpace: 'pre-line' } }, notice.title),
    notice.body
      ? el(StructuredText, {
          key: 'body',
          text: notice.body,
          style: { margin: '6px 0 0', fontSize: 13.5, lineHeight: 1.5, color: T.secondary },
        })
      : null,
    (notice.facts || []).length
      ? el('ul', { key: 'facts', style: { margin: '8px 0 0', padding: '0 0 0 16px', color: T.secondary, fontSize: 13, lineHeight: 1.55 } },
          notice.facts.map((fact, index) => el('li', { key: 'f' + index, style: { whiteSpace: 'pre-line' } }, fact)))
      : null,
    notice.action
      ? el('div', { key: 'action', style: { ...note, marginTop: 10, borderColor: 'color-mix(in srgb, ' + tone.color + ' 35%, ' + T.stroke + ')' } }, [
          el(Codicon, { key: 'i', name: 'arrow-right', size: '0.8rem' }),
          el('span', { key: 't', style: { whiteSpace: 'pre-line' } }, notice.action),
        ])
      : null,
  ])
}

function MonoFlowPage() {
  const { data, isLoading, error, refetch } = useFlow()
  const [tab, setTab] = useState('open')
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeBusy, setNoticeBusy] = useState('')
  const [focusId, setFocusId] = useState('')
  const cardApis = useRef(new Map())

  useEffect(() => {
    if (!notice) return undefined
    const timer = setTimeout(() => setNotice(''), 4000)
    return () => clearTimeout(timer)
  }, [notice])

  async function answer(cardId, payload) {
    setBusy(cardId)
    setNotice('')
    const index = navCards.findIndex(card => card.id === cardId)
    const next = navCards[index + 1] || navCards[index - 1]
    try {
      await api('/cards/' + encodeURIComponent(cardId) + '/answer', { method: 'POST', body: payload })
      setNotice('Answer saved. The agent will be pinged in its session.')
      if (typeof refetch === 'function') await refetch()
      setFocusId(next ? next.id : '')
    } catch (exc) {
      setNotice('Could not save the answer: ' + exc.message)
    } finally {
      setBusy('')
    }
  }

  async function dismiss(cardId) {
    setBusy(cardId)
    setNotice('')
    const index = navCards.findIndex(card => card.id === cardId)
    const next = navCards[index + 1] || navCards[index - 1]
    try {
      await api('/cards/' + encodeURIComponent(cardId) + '/dismiss', {
        method: 'POST',
        body: { reason: 'Dismissed from the card' },
      })
      setNotice('Card dismissed.')
      if (typeof refetch === 'function') await refetch()
      setFocusId(next ? next.id : '')
    } catch (exc) {
      setNotice('Could not dismiss the card: ' + exc.message)
    } finally {
      setBusy('')
    }
  }

  const counts = (data && data.counts) || {}
  const open = (data && data.open) || []
  const parked = (data && data.parked) || []
  const answered = (data && data.answered) || []
  const noticesUnread = (data && data.notices) || []
  const noticesRecent = (data && data.notices_read) || []
  const notices = noticesUnread.concat(noticesRecent.filter(item => !item.unread))
  const all = open.concat(parked).concat(answered)
  const tabs = [
    { id: 'notices', label: 'Notices', count: counts.notices_unread || 0 },
    { id: 'open', label: 'Waiting', count: counts.open || 0 },
    { id: 'answered', label: 'Answered', count: counts.answered || 0 },
    { id: 'all', label: 'All', count: (counts.open || 0) + (counts.parked || 0) + (counts.answered || 0) },
  ]
  const visible = tab === 'notices'
    ? notices
    : tab === 'open' ? open : tab === 'answered' ? answered : all
  const navCards = tab === 'notices' ? [] : visible.filter(card => card.status !== 'answered' && card.status !== 'parked')
  const navKey = navCards.map(card => card.id).join('|')

  async function markNoticeRead(noticeId) {
    setNoticeBusy(noticeId || 'all')
    try {
      if (noticeId) await api('/notices/' + encodeURIComponent(noticeId) + '/read', { method: 'POST', body: {} })
      else await api('/notices/read-all', { method: 'POST', body: {} })
      if (typeof refetch === 'function') await refetch()
    } catch (exc) {
      setNotice('Could not mark the notice: ' + exc.message)
    } finally {
      setNoticeBusy('')
    }
  }

  useEffect(() => {
    if (focusId && !navCards.some(card => card.id === focusId)) setFocusId('')
  }, [focusId, navKey])

  useEffect(() => {
    if (!focusId) return undefined
    const node = document.querySelector('[data-mono-card="' + CSS.escape(focusId) + '"]')
    if (node) node.scrollIntoView({ block: 'nearest' })
    return undefined
  }, [focusId])

  useEffect(() => {
    function onKey(event) {
      const target = event.target
      const tag = target && target.tagName ? String(target.tagName).toLowerCase() : ''
      if (['input', 'textarea', 'select', 'button', 'a'].includes(tag)) return
      if (event.metaKey || event.ctrlKey || event.altKey) return
      if (!navCards.length) return
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        const current = navCards.findIndex(card => card.id === focusId)
        const delta = event.key === 'ArrowDown' ? 1 : -1
        const next = nextCardIndex(current, navCards.length, delta)
        setFocusId(navCards[next].id)
        return
      }
      if (!focusId) return
      const cardApi = cardApis.current.get(focusId)
      if (!cardApi) return
      if (/^[1-9]$/.test(event.key)) {
        event.preventDefault()
        cardApi.select(Number(event.key) - 1)
        return
      }
      if (event.key === 'Enter') {
        event.preventDefault()
        cardApi.submit()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [focusId, navKey])

  function register(cardId, cardApi) {
    if (cardApi) cardApis.current.set(cardId, cardApi)
    else cardApis.current.delete(cardId)
  }

  return el('div', { style: page }, [
    el('div', { key: 'inner', style: inner }, [
      el('header', { key: 'head', style: header }, [
        el('div', { key: 'brand', style: { display: 'flex', alignItems: 'center', gap: 13, minWidth: 0 } }, [
          el('div', { key: 'mark', style: mark }, [
            el('span', { key: 'glyph', style: { fontSize: 22, lineHeight: 1, transform: 'translateY(-1px)' } }, '⌁'),
          ]),
          el('div', { key: 'text', style: { minWidth: 0 } }, [
            el('h1', { key: 'h', style: { margin: 0, fontSize: 22, fontWeight: 680, letterSpacing: '-0.02em', color: T.primary } }, 'Mono-flow'),
            el('p', { key: 'p', style: { margin: '2px 0 0', color: T.secondary, fontSize: 13 } }, 'One flow for everything waiting on you.'),
          ]),
        ]),
        el('div', { key: 'counts', style: { display: 'flex', gap: 8, alignItems: 'center', marginLeft: 'auto', flexWrap: 'wrap' } }, [
          el('span', { key: 'waiting', style: { ...pill, borderColor: open.length ? 'color-mix(in srgb, ' + T.accent + ' 45%, transparent)' : T.stroke, color: open.length ? T.accent : T.secondary } },
            open.length + ' waiting'),
          el('span', { key: 'today', style: { ...pill, color: T.secondary } }, (counts.answered_today || 0) + ' today'),
          (counts.pending_delivery || 0)
            ? el('span', { key: 'queue', style: { ...pill, color: T.amber, borderColor: 'color-mix(in srgb, ' + T.amber + ' 45%, transparent)' } }, counts.pending_delivery + ' ping queue')
            : null,
          (counts.undeliverable_delivery || 0)
            ? el('span', { key: 'undeliverable', title: 'Answers that could not be delivered: the target session has ended', style: { ...pill, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' } }, counts.undeliverable_delivery + ' answers not delivered')
            : null,
          ((counts.rejected_delivery || 0) + (counts.unconfirmed_delivery || 0))
            ? el('span', { key: 'unconfirmed', title: 'Answers the session rejected or never confirmed; review in audit', style: { ...pill, color: T.red, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' } }, ((counts.rejected_delivery || 0) + (counts.unconfirmed_delivery || 0)) + ' unconfirmed')
            : null,
          el('button', {
            key: 'refresh',
            type: 'button',
            onClick: () => refetch(),
            title: 'Refresh',
            style: { ...iconButton },
          }, el(Codicon, { key: 'i', name: 'refresh', size: '0.9rem' })),
        ]),
      ]),

      el('div', { key: 'tabs', style: { display: 'flex', gap: 6, marginTop: 18, flexWrap: 'wrap' } },
        tabs.map(item => el('button', {
          key: 'tab-' + item.id,
          type: 'button',
          onClick: () => {
            setTab(item.id)
            setFocusId('')
          },
          style: {
            ...tabButton,
            color: tab === item.id ? T.primary : T.secondary,
            background: tab === item.id ? T.surfaceHover : 'transparent',
            borderColor: tab === item.id ? T.strokeStrong : 'transparent',
          },
        }, [item.label, el('span', { key: 'n', style: { color: tab === item.id ? T.accent : T.tertiary, marginLeft: 6, fontSize: 11.5 } }, String(item.count))]))),

      el('div', { key: 'keys', style: { color: T.tertiary, fontSize: 11.5, marginTop: 8 } },
        tab === 'notices'
          ? 'Notices are receipts and alerts. They require no answer and ping no session.'
          : '↑↓ browse · 1-9 select · ↵ send'),

      notice
        ? el('div', { key: 'notice', style: { ...note, marginTop: 12, color: T.secondary } }, [
            el(Codicon, { key: 'i', name: 'info', size: '0.8rem' }),
            el('span', { key: 't' }, notice),
          ])
        : null,

      error
        ? el('div', { key: 'error', style: { ...cardStyle, marginTop: 12, borderColor: 'color-mix(in srgb, ' + T.red + ' 45%, transparent)' } }, [
            el('div', { key: 't', style: { color: T.red, fontWeight: 600 } }, 'The Mono-flow backend is not responding.'),
            el('div', { key: 'd', style: { color: T.secondary, fontSize: 12.5, marginTop: 4 } }, String(error.message || error)),
            el('button', { key: 'b', type: 'button', onClick: () => refetch(), style: { ...primaryButton, marginTop: 10 } }, 'Try again'),
          ])
        : null,

      el('main', { key: 'main', style: { marginTop: 14, display: 'flex', flexDirection: 'column', gap: 10 } }, [
        isLoading && !data
          ? el(Skeleton, { key: 'loading' })
          : tab === 'notices' && visible.length
            ? [
                el('div', { key: 'notice-head', style: { display: 'flex', alignItems: 'center', gap: 8, color: T.tertiary, fontSize: 12, marginBottom: 2 } }, [
                  el('span', { key: 'c' }, (counts.notices_unread || 0) + ' new · ' + visible.length + ' shown'),
                  (counts.notices_unread || 0)
                    ? el('button', {
                        key: 'all',
                        type: 'button',
                        disabled: noticeBusy === 'all',
                        onClick: () => markNoticeRead(''),
                        style: { ...tabButton, marginLeft: 'auto', color: T.secondary, borderColor: T.stroke },
                      }, noticeBusy === 'all' ? 'Saving…' : 'Mark all as read')
                    : null,
                ]),
                ...visible.map(item => el(NoticeCard, {
                  key: item.id,
                  notice: item,
                  busy: noticeBusy === item.id,
                  onRead: markNoticeRead,
                })),
              ]
            : visible.length
              ? visible.map(card => {
                  if (card.status === 'answered') return el(AnsweredCard, { key: card.id, card })
                  if (card.status === 'parked') return el(ParkedCard, { key: card.id, card })
                  return el(OpenCard, {
                    key: card.id,
                    card,
                    busy: busy === card.id,
                    onAnswer: answer,
                    onDismiss: dismiss,
                    focused: focusId === card.id,
                    onFocus: setFocusId,
                    register,
                  })
                })
              : el('div', { key: 'empty', style: emptyState }, [
                  el('div', { key: 'icon', style: { ...mark, width: 46, height: 46, borderRadius: 14, margin: '0 auto 12px' } }, [
                    el(Codicon, { key: 'i', name: tab === 'answered' ? 'check' : tab === 'notices' ? 'bell' : 'comment-discussion', size: '1.15rem', style: { color: T.accent } }),
                  ]),
                  el('div', { key: 'h', style: { color: T.primary, fontWeight: 650, fontSize: 15 } },
                    tab === 'open' ? 'Nothing is waiting right now.' : tab === 'answered' ? 'No answers yet.' : tab === 'notices' ? 'No notices.' : 'The flow is empty.'),
                  el('div', { key: 'p', style: { color: T.tertiary, fontSize: 13, marginTop: 4 } },
                    tab === 'open'
                      ? 'When an agent needs a decision, a permission or an answer, the card lands here.'
                      : tab === 'notices'
                        ? 'Receipts, alerts and status reports from jobs land here instead of in a chat channel.'
                        : 'Answers you give here are pinged back to the agent session automatically.'),
                ]),
      ]),

      el('footer', { key: 'foot', style: footer }, [
        el(Codicon, { key: 'i', name: 'broadcast', size: '0.75rem' }),
        el('span', { key: 't' }, 'Answer here → the agent is pinged in its session. Cards are created with the '),
        el('span', { key: 'code', style: mono }, 'mono-flow'),
        el('span', { key: 't2' }, ' CLI.'),
      ]),
    ]),
  ])
}

const page = {
  height: '100%',
  minHeight: 0,
  overflowY: 'auto',
  padding: '26px 22px 60px',
  background: 'transparent',
  color: T.primary,
}
const inner = { maxWidth: 980, margin: '0 auto' }
const header = { display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }
const mark = {
  width: 42,
  height: 42,
  borderRadius: 13,
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  color: T.accent,
  background: 'linear-gradient(145deg, color-mix(in srgb, ' + T.accent + ' 22%, transparent), color-mix(in srgb, ' + T.accent + ' 6%, transparent))',
  border: '1px solid color-mix(in srgb, ' + T.accent + ' 35%, ' + T.stroke + ')',
  boxShadow: '0 8px 24px color-mix(in srgb, ' + T.accent + ' 12%, transparent)',
  flex: '0 0 auto',
}
const cardStyle = {
  background: T.surface,
  border: '1px solid ' + T.stroke,
  borderRadius: 14,
  padding: '14px 16px 13px',
  boxShadow: '0 1px 0 rgba(255,255,255,0.02)',
}
const question = { margin: '8px 0 0', fontSize: 15.5, lineHeight: 1.35, fontWeight: 650, color: T.primary, letterSpacing: '-0.01em' }
const meta = { display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap', fontSize: 12, color: T.tertiary }
const avatar = {
  width: 28,
  height: 28,
  borderRadius: 9,
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  fontSize: 11.5,
  fontWeight: 750,
  letterSpacing: '0.02em',
  color: T.accent,
  background: 'color-mix(in srgb, ' + T.accent + ' 16%, transparent)',
  border: '1px solid color-mix(in srgb, ' + T.accent + ' 28%, transparent)',
}
const chip = {
  padding: '1px 7px',
  borderRadius: 999,
  border: '1px solid ' + T.stroke,
  fontSize: 10.5,
  lineHeight: '17px',
  whiteSpace: 'nowrap',
}
const badge = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 4,
  padding: '1px 7px',
  borderRadius: 999,
  border: '1px solid ' + T.stroke,
  fontSize: 10.5,
  lineHeight: '17px',
  whiteSpace: 'nowrap',
}
const pill = {
  display: 'inline-flex',
  alignItems: 'center',
  padding: '3px 10px',
  borderRadius: 999,
  border: '1px solid ' + T.stroke,
  fontSize: 11.5,
  whiteSpace: 'nowrap',
}
const optionRow = {
  display: 'flex',
  alignItems: 'flex-start',
  gap: 10,
  width: '100%',
  textAlign: 'left',
  padding: '9px 11px',
  borderRadius: 10,
  border: '1px solid ' + T.stroke,
  background: T.surface,
  cursor: 'pointer',
  color: T.primary,
  font: 'inherit',
}
const numberBadge = {
  width: 20,
  height: 20,
  borderRadius: 6,
  flex: '0 0 auto',
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  border: '1px solid ' + T.strokeStrong,
  color: T.secondary,
  fontSize: 10.5,
  fontWeight: 750,
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
}
const note = {
  display: 'flex',
  alignItems: 'flex-start',
  gap: 7,
  marginTop: 9,
  padding: '7px 10px',
  borderRadius: 9,
  border: '1px solid ' + T.stroke,
  background: 'color-mix(in srgb, ' + T.accent + ' 5%, transparent)',
  color: T.secondary,
  fontSize: 12.5,
  lineHeight: 1.45,
}
const textarea = {
  width: '100%',
  boxSizing: 'border-box',
  marginTop: 10,
  padding: '9px 11px',
  borderRadius: 10,
  border: '1px solid ' + T.stroke,
  background: 'transparent',
  color: T.primary,
  font: 'inherit',
  fontSize: 13.5,
  lineHeight: 1.45,
  resize: 'vertical',
  minHeight: 52,
  outline: 'none',
}
const primaryButton = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 6,
  padding: '6px 12px',
  borderRadius: 9,
  border: '1px solid color-mix(in srgb, ' + T.accent + ' 55%, ' + T.stroke + ')',
  background: 'color-mix(in srgb, ' + T.accent + ' 18%, transparent)',
  color: T.primary,
  fontSize: 12.5,
  fontWeight: 600,
  cursor: 'pointer',
  font: 'inherit',
}
const iconButton = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  width: 30,
  height: 30,
  borderRadius: 9,
  border: '1px solid ' + T.stroke,
  background: 'transparent',
  color: T.secondary,
  cursor: 'pointer',
}
const tabButton = {
  display: 'inline-flex',
  alignItems: 'center',
  padding: '5px 10px',
  borderRadius: 9,
  border: '1px solid transparent',
  background: 'transparent',
  fontSize: 12.5,
  fontWeight: 600,
  cursor: 'pointer',
  font: 'inherit',
}
const answerBox = {
  display: 'flex',
  alignItems: 'flex-start',
  gap: 9,
  marginTop: 9,
  padding: '9px 11px',
  borderRadius: 10,
  border: '1px solid color-mix(in srgb, ' + T.green + ' 30%, ' + T.stroke + ')',
  background: 'color-mix(in srgb, ' + T.green + ' 7%, transparent)',
}
const emptyState = {
  textAlign: 'center',
  padding: '48px 20px',
  border: '1px dashed ' + T.stroke,
  borderRadius: 16,
  background: 'color-mix(in srgb, ' + T.surface + ' 55%, transparent)',
}
const footer = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  gap: 5,
  marginTop: 26,
  color: T.tertiary,
  fontSize: 11.5,
  flexWrap: 'wrap',
}
const mono = { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', fontSize: 11.5 }
const linkButton = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 3,
  marginTop: 5,
  padding: 0,
  border: 0,
  background: 'transparent',
  color: T.accent,
  fontSize: 11.5,
  cursor: 'pointer',
  font: 'inherit',
}

export default {
  id: ID,
  name: 'Mono-flow',
  defaultEnabled: true,
  register(ctx) {
    _ctx = ctx
    ctx.registerMany([
      {
        id: 'route',
        area: ROUTES_AREA,
        title: 'Mono-flow',
        data: { path: ROUTE_PATH },
        render: () => jsx(MonoFlowPage, {}),
      },
      {
        id: 'sidebar-nav',
        area: SIDEBAR_NAV_AREA,
        title: 'Mono-flow',
        data: { path: ROUTE_PATH, label: 'Mono-flow', codicon: 'comment-discussion' },
      },
    ])
    ctx.onDispose(() => {
      _ctx = null
    })
  },
}

/** For tests only: pure logic without React. */
export const __internals = {
  ROUTE_PATH,
  T,
  initials,
  nextCardIndex,
  statusLabel,
  deliveryState,
  PRIORITY,
  contextBlocks,
  contextPreview,
  contextBlockNode,
  blockNode,
  StructuredText,
  Question,
  OpenCard,
  NoticeCard,
}
