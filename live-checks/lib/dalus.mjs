#!/usr/bin/env node
// Read parameters from a Dalus model live, read only, through the Dalus public API (v1, alpha).
//
//     import { Dalus } from './lib/dalus.mjs'
//     const snapshot = await Dalus.fromEnv().snapshot()  // DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL, DALUS_BRANCH
//     const limit = snapshot.parameter({ name: 'max_mass', part: 'Launch', unit: 'gram', prefix: 'kilo' }).value
//
// A snapshot is one consistent read of the branch: every part and variable at one revision.
// Run it to find names:  node lib/dalus.mjs models | list [--search text] [--model id] [--branch slug]
//
// Node 20+, no dependencies.

import { isIPv6 } from 'node:net'
import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

const USER_AGENT = 'dalus-live-checks-example/1.0'
const PAGE_SIZE = 500 // the largest `limit` the API accepts
const MAX_RETRY_AFTER_SECONDS = 60
const DEFAULT_RETRY_AFTER_SECONDS = 5
const MAX_TRANSIENT_RETRIES = 3
const MAX_READ_ATTEMPTS = 4 // the first read and up to 3 restarts
const RESPONSE_DEADLINE_MS = 300_000 // the longest a whole response may take, however it trickles in
const READ_DEADLINE_MS = 600_000 // the longest one read of the model may take: every page and retry together
const MAX_JSON_DEPTH = 64 // far deeper than any Dalus response
const MAX_VALUE_DEPTH = 32 // arrays inside arrays; deeper than any parameter
const NON_FINITE = { Infinity: Infinity, '-Infinity': -Infinity, NaN: NaN }
const KNOWN_STATUSES = [undefined, null, 'nonFinite', 'stale']
export const EXIT_OK = 0
export const EXIT_ERROR = 2

// ---- errors ------------------------------------------------------------------------------

/** Every error this module raises about Dalus or its answers. */
export class DalusError extends Error {
  get name() {
    return this.constructor.name
  }
}
export class ConfigError extends DalusError {}
export class NotFound extends DalusError {}
export class AmbiguousName extends DalusError {}
export class UnitMismatch extends DalusError {}
/** Dalus could not recalculate this formula or one of its inputs, so the value may be out of date. */
export class StaleValue extends DalusError {}
export class ApiError extends DalusError {
  constructor(status, body, secret, retryAfter) {
    const text = (key) => (body && typeof body === 'object' && typeof body[key] === 'string' ? body[key] : null)
    const code = text('code') ?? `http_${status}`
    let message = `${status} ${code}: ${text('message') ?? text('error') ?? ''}`
    if (text('requestId')) message += ` (requestId ${text('requestId')})`
    super(mask(message, secret))
    Object.assign(this, { status, code, retryAfter })
  }
}

/** The text with every copy of the secret replaced by ***. */
export function mask(text, secret) {
  return secret ? String(text).replaceAll(secret, '***') : String(text)
}

/** One line of terminal output: control characters (line breaks included) and lone surrogates escaped. */
export function clean(text) {
  return String(text).replace(/[\x00-\x1f\x7f-\x9f\u2028\u2029]|[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'))
}

// ---- HTTP --------------------------------------------------------------------------------

const LABEL = '[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
const ORIGIN = new RegExp(`^https?://(?:(?:${LABEL}\\.)*${LABEL}|\\[([0-9A-Fa-f:.]+)\\])(?::([0-9]{1,5}))?/?$`)
const LOOPBACK = /^http:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?\/?$/
const KEY_TEXT = /^[\x21-\x7e]+$/

function isOrigin(url) {
  const match = ORIGIN.exec(url)
  if (!match) return false
  if (match[1] && !isIPv6(match[1])) return false
  return match[2] === undefined || (Number(match[2]) > 0 && Number(match[2]) <= 65535)
}

const sleepSeconds = (seconds) => new Promise((resolve) => setTimeout(resolve, seconds * 1000))

export class Client {
  constructor({ url, apiKey, sleep = sleepSeconds, responseDeadlineMs = RESPONSE_DEADLINE_MS, readDeadlineMs = READ_DEADLINE_MS }) {
    if (!url || !apiKey) throw new ConfigError('Set DALUS_API_URL and DALUS_API_KEY.')
    if (!KEY_TEXT.test(apiKey)) throw new ConfigError('DALUS_API_KEY contains spaces, line breaks or other characters a key cannot have. Copy it again.')
    if (!url.startsWith('https://') && !LOOPBACK.test(url)) {
      throw new ConfigError('DALUS_API_URL must start with https:// (plain http only for localhost), so the key is never sent in clear text.')
    }
    if (!isOrigin(url)) {
      throw new ConfigError(`DALUS_API_URL ${JSON.stringify(mask(url, apiKey))} is not an origin such as https://eu.app.dalus.io: a host name (internationalised names in their xn-- form) or IP address, an optional port, and nothing else.`)
    }
    this.baseUrl = url.replace(/\/$/, '')
    this.apiKey = apiKey
    this.sleep = sleep
    this.responseDeadlineMs = responseDeadlineMs
    this.readDeadlineMs = readDeadlineMs
  }

  async request(path, query, deadline = Infinity) {
    let url = this.baseUrl + path
    if (query) {
      const params = new URLSearchParams()
      for (const [key, value] of Object.entries(query)) if (value !== undefined && value !== null) params.set(key, String(value))
      url += '?' + params
    }
    const remaining = deadline - Date.now()
    if (remaining <= 0) throw this.readTooLong()
    const signal = AbortSignal.timeout(Math.min(this.responseDeadlineMs, remaining)) // covers the headers and the whole body
    let response, raw
    try {
      response = await fetch(url, {
        headers: { Authorization: 'Bearer ' + this.apiKey, Accept: 'application/json', 'User-Agent': USER_AGENT },
        redirect: 'manual', // a redirect would carry the key to another host; the API never redirects
        signal,
      })
      if (response.status >= 300 && response.status < 400) {
        await response.body?.cancel()
        throw new ConfigError(`${this.baseUrl} answered with a redirect (${response.status}) to ${JSON.stringify(clean(response.headers.get('location') ?? ''))}. Set DALUS_API_URL to the final https origin.`)
      }
      if (response.ok && response.status !== 200) {
        await response.body?.cancel()
        throw new DalusError(`Dalus answered a read with status ${response.status}; only 200 is a complete answer.`)
      }
      raw = new Uint8Array(await response.arrayBuffer())
    } catch (error) {
      if (error instanceof DalusError) throw error
      if (signal.aborted) {
        if (remaining < this.responseDeadlineMs) throw this.readTooLong()
        throw new DalusError(`Dalus took more than ${this.responseDeadlineMs / 1000} seconds to send one response; stopping.`)
      }
      if (response && !response.ok) raw = new Uint8Array() // the error body was cut short; the status still says what happened
      else throw new DalusError(mask(`Could not reach ${this.baseUrl}: ${error.cause?.message ?? error.message}`, this.apiKey))
    }
    if (!response.ok) {
      const text = new TextDecoder().decode(raw) // only read for its message, so lenient
      let body
      try {
        body = JSON.parse(text)
      } catch {
        body = { message: mask(text, this.apiKey).slice(0, 200) } // masked before it is cut, or a cut key would show
      }
      throw new ApiError(response.status, body, this.apiKey, response.headers.get('retry-after'))
    }
    let text
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(raw)
    } catch {
      throw new DalusError('Dalus sent a response that is not valid UTF-8')
    }
    let body
    try {
      body = JSON.parse(text)
    } catch {
      // The parser's message quotes the body, which could hold part of the key: name only what was sent.
      throw new DalusError(`Dalus sent a ${response.status} response that is not JSON (content-type ${JSON.stringify(clean(mask(response.headers.get('content-type') ?? 'none', this.apiKey)))}).`)
    }
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new DalusError('Dalus sent a response that is not a JSON object')
    checkDepth(body)
    return body
  }

  readTooLong() {
    return new DalusError(`Reading the model took more than ${this.readDeadlineMs / 1000} seconds; stopping.`)
  }

  /** Reads change nothing, so 429 and 503 are retried after Retry-After, unless the wait would pass the deadline. */
  async get(path, query, deadline = Infinity) {
    for (let attempt = 0; ; attempt += 1) {
      try {
        return await this.request(path, query, deadline)
      } catch (error) {
        if (!(error instanceof ApiError) || ![429, 503].includes(error.status) || attempt === MAX_TRANSIENT_RETRIES) throw error
        const seconds = retryAfter(error.retryAfter)
        if (Date.now() + seconds * 1000 >= deadline) throw this.readTooLong()
        await this.sleep(seconds)
      }
    }
  }

  /** Every item of a paged listing, following nextOffset. */
  async pages(path, query, key, deadline) {
    const items = []
    for (let offset = 0; offset !== null; ) {
      const page = await this.get(path, { ...query, offset }, deadline)
      const found = list(page, key)
      for (const item of found) items.push(item) // a spread of a huge page would overflow the call stack
      offset = nextOffset(page, offset, found.length)
    }
    return items
  }
}

function retryAfter(header) {
  const seconds = header === null || header === undefined || header.trim() === '' ? NaN : Number(header)
  return Number.isFinite(seconds) ? Math.min(Math.max(seconds, 0), MAX_RETRY_AFTER_SECONDS) : DEFAULT_RETRY_AFTER_SECONDS
}

/** Refuse a response nested deeper than MAX_JSON_DEPTH where it arrives. A variable's value is left
 * out: a deep one is refused at lookup, so one odd variable does not make the branch unreadable. */
function checkDepth(body) {
  const variables = Array.isArray(body.model?.variables) ? new Set(body.model.variables) : new Set()
  const stack = [[body, 1]]
  while (stack.length) {
    const [item, depth] = stack.pop()
    if (depth > MAX_JSON_DEPTH) throw new DalusError(`Dalus sent a response nested deeper than ${MAX_JSON_DEPTH} levels`)
    const skipValue = variables.has(item)
    for (const [key, child] of Object.entries(item)) {
      if (child && typeof child === 'object' && !(skipValue && key === 'value')) stack.push([child, depth + 1])
    }
  }
}

function list(container, key) {
  const items = container[key]
  if (!Array.isArray(items) || !items.every((item) => item && typeof item === 'object' && !Array.isArray(item))) {
    throw new DalusError(`Dalus sent no list of objects under ${JSON.stringify(key)}`)
  }
  return items
}

/** Where the next page starts, or null. Dalus sends exactly offset + count; anything else would skip or loop. */
function nextOffset(page, offset, count) {
  const next = page.nextOffset
  if (next === undefined || next === null) {
    if (offset > 0 && count === 0) throw new DalusError(`Dalus sent an empty page at offset ${offset}; stopping instead of guessing the list ended.`)
    return null
  }
  if (!Number.isInteger(next) || count === 0 || next !== offset + count) {
    throw new DalusError(`Dalus returned nextOffset ${clean(JSON.stringify(next))} after ${count} elements at offset ${offset}; stopping instead of looping.`)
  }
  return next
}

function modelPath(model) {
  try {
    return '/api/v1/models/' + encodeURIComponent(model)
  } catch {
    throw new DalusError('Cannot send that model id in a request; it is not valid text.')
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** A branchId or a branch slug such as `main`. An id never falls back to a slug that spells it. */
export async function resolveBranch(client, model, branch, deadline) {
  const branches = await client.pages(modelPath(model) + '/branches', {}, 'branches', deadline)
  if (!branches.every((b) => typeof b.branchId === 'string' && (b.slug === undefined || typeof b.slug === 'string'))) throw new DalusError('Dalus sent a branch whose branchId or slug is not text')
  if (new Set(branches.map((b) => b.branchId)).size !== branches.length) throw new DalusError('Dalus sent a branchId more than once')
  const ids = (match) => new Set(branches.filter(match).map((b) => b.branchId))
  const byId = ids((b) => b.branchId.toLowerCase() === branch.toLowerCase())
  const bySlug = ids((b) => b.slug === branch)
  if (new Set([...byId, ...bySlug]).size > 1) throw new ConfigError(`${JSON.stringify(branch)} is one branch's id and another branch's slug; use the other value.`)
  if (UUID.test(branch)) {
    if (byId.size) return [...byId][0]
    throw new NotFound(`No branch with id ${JSON.stringify(branch)}.`)
  }
  if (bySlug.size) return [...bySlug][0]
  throw new NotFound(`No branch with slug ${JSON.stringify(branch)}. Branches: ${branches.map((b) => b.slug ?? '(no slug)').join(', ')}`)
}

// ---- parameters --------------------------------------------------------------------------

/** A fresh copy of a value, with Infinity, -Infinity and NaN, which JSON cannot carry, made numbers
 * when Dalus marks the variable. Throws past MAX_VALUE_DEPTH. */
function plainValue(variable) {
  const convert = variable.valueStatus === 'nonFinite' || variable.valueStatus === 'stale'
  const plain = (item, depth) => {
    if (item && typeof item === 'object') {
      if (depth >= MAX_VALUE_DEPTH) throw new DalusError(`Dalus sent variable ${variable.id} with a value nested deeper than ${MAX_VALUE_DEPTH} levels`)
      if (Array.isArray(item)) return item.map((x) => plain(x, depth + 1))
      return Object.fromEntries(Object.entries(item).map(([k, x]) => [k, plain(x, depth + 1)]))
    }
    return convert && typeof item === 'string' && Object.hasOwn(NON_FINITE, item) ? NON_FINITE[item] : item
  }
  return plain(variable.value, 0)
}

/** A number as text: up to 15 significant digits, so float noise such as 3.6000000000000005 reads
 * 3.6 while two values more than one part in 10^12 apart still read differently. */
export function showNumber(value) {
  if (!Number.isFinite(value)) return String(value)
  const rounded = Number(value.toPrecision(15))
  return String(Number.isFinite(rounded) ? rounded : value) // the largest doubles round up past the largest double
}

function showValue(value) {
  if (value === undefined || value === null) return '(no value)'
  if (typeof value === 'number') return showNumber(value)
  if (typeof value === 'object') return JSON.stringify(value, (_, x) => (typeof x === 'number' && !Number.isFinite(x) ? String(x) : x))
  return String(value)
}

/** The value with its SI prefix and unit, as Dalus shows it: `0.12 kilo watt hour`. */
export function quantity(value, prefix, unit) {
  return [showValue(value), prefix, unit].filter((x) => x !== null && x !== undefined).join(' ')
}

/** One consistent read of a branch: every part and variable at one revision. */
export class Snapshot {
  constructor({ model, branch, branchId, revision, parts, variables }) {
    Object.assign(this, { model, branch, branchId, revision })
    for (const [kind, elements] of [['part', parts], ['variable', variables]]) {
      const ids = elements.map((e) => e.id)
      if (!ids.every((id) => typeof id === 'string')) throw new DalusError(`Dalus sent a ${kind} without an id`)
      if (new Set(ids).size !== ids.length) throw new DalusError(`Dalus sent a ${kind} id more than once`)
    }
    const textOrNull = (x) => x === undefined || x === null || typeof x === 'string'
    for (const v of variables) {
      if (!('unitName' in v && 'prefix' in v)) throw new DalusError(`Dalus sent variable ${v.id} without unitName and prefix`)
      if (![v.name, v.unitName, v.prefix, v.valueStatus].every(textOrNull)) {
        throw new DalusError(`Dalus sent variable ${v.id} with a name, unit, prefix or valueStatus that is not text`)
      }
    }
    this.parts = new Map(parts.map((p) => [p.id, p]))
    this.variables = new Map(variables.map((v) => [v.id, v]))
    this.owners = new Map() // variable id -> ids of the parts that own it
    for (const part of parts) {
      const attributeIds = 'attributeIds' in part ? part.attributeIds : [] // absent is none; null is not a list
      if (!Array.isArray(attributeIds) || !attributeIds.every((a) => typeof a === 'string')) {
        throw new DalusError(`Dalus sent part ${part.id} with attributeIds that are not a list of ids`)
      }
      for (const varId of new Set(attributeIds)) {
        if (this.variables.has(varId)) this.owners.set(varId, [...(this.owners.get(varId) ?? []), part.id]) // dangling ids are skipped
      }
    }
  }

  /** How a part is shown: its label, or its id when it has none. Lookups match only real labels. */
  label(partId) {
    const label = this.parts.get(partId).label
    return typeof label === 'string' && label ? label : partId
  }

  describe(varId) {
    const owners = this.owners.get(varId)
    const where = owners ? ' in ' + owners.map((p) => this.label(p)).join(', ') : ' (in no part)'
    return `${this.variables.get(varId).name}${where} (id ${varId})`
  }

  /** Every variable of the branch, once each, as it is: stale and unknown statuses included. */
  parameters() {
    return [...this.variables.keys()].map((id) => this.#parameter(id, this.owners.get(id)?.[0] ?? null, { listing: true }))
  }

  /**
   * One variable, by `name` (with `part`, a label or id, when the name is not unique) or by `id`.
   * Pass `unit` (and `prefix`, default none; `unit: null` means no unit) to refuse a value whose unit or
   * SI prefix changed in Dalus. A stale value is refused unless `allowStale`.
   */
  parameter({ name, part, id, unit, prefix, allowStale = false }) {
    if ((name === undefined) === (id === undefined)) throw new TypeError('Pass a name or an id, not both.')
    if (unit === undefined && prefix !== undefined && prefix !== null) throw new TypeError('prefix is checked together with unit; pass unit as well.')
    let partId
    if (id !== undefined) {
      if (!this.variables.has(id)) throw new NotFound(`No variable with id ${JSON.stringify(id)} on this branch.`)
      partId = this.owners.get(id)?.[0] ?? null
      if (part !== undefined) {
        partId = this.#part(part)
        if (!(this.owners.get(id) ?? []).includes(partId)) throw new NotFound(`${this.describe(id)} is not owned by part ${JSON.stringify(part)}.`)
      }
    } else {
      ;[id, partId] = this.#find(name, part)
    }
    const found = this.#parameter(id, partId, { allowStale })
    if (unit !== undefined && (found.unit !== unit || found.prefix !== (prefix ?? null))) {
      const expected = [prefix, unit].filter(Boolean).join(' ') || 'no unit'
      throw new UnitMismatch(`${found.name} in ${found.part ?? 'the model'} is ${found.quantity} in Dalus; expected ${expected}.`)
    }
    return found
  }

  #find(name, part) {
    let matches
    let partId = null
    if (part === undefined) {
      matches = [...this.variables.keys()].filter((v) => this.variables.get(v).name === name)
    } else {
      partId = this.#part(part)
      matches = [...this.variables.keys()].filter((v) => (this.owners.get(v) ?? []).includes(partId) && this.variables.get(v).name === name)
    }
    if (matches.length > 1) {
      const hint = part === undefined ? 'Name the part.' : 'Use the variable id.'
      throw new AmbiguousName(`${matches.length} variables are called ${JSON.stringify(name)}: ${matches.map((v) => this.describe(v)).join('; ')}. ${hint}`)
    }
    if (matches.length) return [matches[0], partId ?? this.owners.get(matches[0])?.[0] ?? null]
    const elsewhere = [...this.variables.keys()].filter((v) => this.variables.get(v).name === name).map((v) => this.describe(v))
    if (elsewhere.length) throw new NotFound(`No ${JSON.stringify(name)} in ${part}. Found: ${elsewhere.join('; ')}.`)
    const close = closeMatches(String(name), [...new Set([...this.variables.values()].map((v) => String(v.name)))])
    throw new NotFound(`No variable called ${JSON.stringify(name)} on this branch.${close.length ? ` Did you mean: ${close.join(', ')}?` : ''}`)
  }

  #part(part) {
    if (UUID.test(part)) {
      // A UUID names a part by id only: it never falls back to a part labelled with that text, and a
      // part whose label spells another part's id makes the name ambiguous.
      const labelledAsId = [...this.parts.values()].some((p) => p.label === part && p.id !== part)
      if (this.parts.has(part) && labelledAsId) throw new AmbiguousName(`${JSON.stringify(part)} is one part's id and another part's label; rename that part in Dalus.`)
      if (this.parts.has(part)) return part
      throw new NotFound(`No part with id ${JSON.stringify(part)} on this branch.`)
    }
    const labelled = [...this.parts.values()].filter((p) => p.label === part).map((p) => p.id)
    if (this.parts.has(part)) {
      if (labelled.length && !(labelled.length === 1 && labelled[0] === part)) throw new AmbiguousName(`${JSON.stringify(part)} is one part's id and another part's label; use the other part's id.`)
      return part
    }
    if (labelled.length > 1) throw new AmbiguousName(`${labelled.length} parts are labelled ${JSON.stringify(part)}; use one of their ids: ${labelled.join(', ')}.`)
    if (!labelled.length) throw new NotFound(`No part ${JSON.stringify(part)}. Parts: ${[...this.parts.keys()].map((p) => this.label(p)).sort().join(', ')}.`)
    return labelled[0]
  }

  #parameter(id, partId, { allowStale = false, listing = false }) {
    const variable = this.variables.get(id)
    let status = variable.valueStatus ?? null
    if (!KNOWN_STATUSES.includes(status) && !listing) throw new DalusError(`${this.describe(id)} has valueStatus ${JSON.stringify(status)}, which this script does not know; not using it.`)
    if (status === 'stale' && !allowStale && !listing) {
      throw new StaleValue(`Dalus could not recalculate ${this.describe(id)}, so its value may be out of date. Fix the formula in Dalus.`)
    }
    let value
    try {
      value = plainValue(variable)
    } catch (error) {
      if (!listing) throw error
      status = 'tooDeep' // listed so the rest of the branch stays readable
    }
    const parameter = {
      id,
      name: variable.name ?? null,
      part: partId ? this.label(partId) : null,
      parts: (this.owners.get(id) ?? []).map((p) => this.label(p)),
      value,
      unit: variable.unitName ?? null,
      prefix: variable.prefix ?? null,
      status,
      revision: this.revision,
    }
    parameter.quantity = status === 'tooDeep' ? '(value nested too deep to read)' : quantity(value, parameter.prefix, parameter.unit)
    return parameter
  }
}

/** Up to three names close to `word` (similarity of at least 0.6, by edit distance). */
function closeMatches(word, names) {
  const distance = (a, b) => {
    let previous = Array.from({ length: b.length + 1 }, (_, i) => i)
    for (let i = 1; i <= a.length; i += 1) {
      const row = [i]
      for (let j = 1; j <= b.length; j += 1) row[j] = Math.min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1))
      previous = row
    }
    return previous[b.length]
  }
  return names
    .map((name) => [1 - distance(word, name) / Math.max(word.length, name.length, 1), name])
    .filter(([score]) => score >= 0.6)
    .sort((a, b) => b[0] - a[0] || a[1].localeCompare(b[1]))
    .slice(0, 3)
    .map(([, name]) => name)
}

/** Live, read-only access to one Dalus model branch. */
export class Dalus {
  constructor({ url, apiKey, model, branch = 'main', sleep, responseDeadlineMs, readDeadlineMs }) {
    if (!model) throw new ConfigError('Name the model: set DALUS_MODEL to its id (npm run models).')
    if (!KEY_TEXT.test(model)) throw new ConfigError('DALUS_MODEL must be a model id (npm run models); it has spaces or other characters an id cannot have.')
    this.client = new Client({ url, apiKey, sleep, responseDeadlineMs, readDeadlineMs })
    this.model = model
    this.branch = branch || 'main'
  }

  /** DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL and DALUS_BRANCH (default `main`). */
  static fromEnv(env = process.env, options = {}) {
    return new Dalus({ url: env.DALUS_API_URL, apiKey: env.DALUS_API_KEY, model: env.DALUS_MODEL, branch: env.DALUS_BRANCH || 'main', ...options })
  }

  async #collection(branchId, name, revision, deadline) {
    const items = []
    const query = { branchId, collections: name, limit: PAGE_SIZE }
    for (let offset = 0; offset !== null; ) {
      const page = await this.client.get(modelPath(this.model), { ...query, offset }, deadline)
      if (typeof page.revision !== 'string' || !page.revision || !page.model || typeof page.model !== 'object' || Array.isArray(page.model)) {
        throw new DalusError('Dalus sent a model read without a revision or model')
      }
      revision ??= page.revision
      if (page.revision !== revision) return null // the branch changed: stop at the first page that shows it
      const found = list(page.model, name)
      if (found.length > PAGE_SIZE) throw new DalusError(`Dalus sent ${found.length} ${name} on one page, more than the ${PAGE_SIZE} asked for; stopping.`)
      for (const item of found) items.push(item)
      offset = nextOffset(page, offset, found.length)
    }
    return { items, revision }
  }

  /** Read the branch: parts then variables at the parts' revision, restarting if it changed in between. */
  async snapshot() {
    const deadline = Date.now() + this.client.readDeadlineMs // one deadline for every request of this read
    const branchId = await resolveBranch(this.client, this.model, this.branch, deadline)
    for (let attempt = 0; attempt < MAX_READ_ATTEMPTS; attempt += 1) {
      const parts = await this.#collection(branchId, 'parts', undefined, deadline)
      if (!parts) continue
      const variables = await this.#collection(branchId, 'variables', parts.revision, deadline)
      if (variables) return new Snapshot({ model: this.model, branch: this.branch, branchId, revision: parts.revision, parts: parts.items, variables: variables.items })
    }
    throw new DalusError('The model kept changing while it was being read; try again.')
  }
}

// ---- command line ------------------------------------------------------------------------

const USAGE = 'usage: node lib/dalus.mjs models | list [--search text] [--model id] [--branch slug-or-id]'

export async function main(argv = process.argv.slice(2), { env = process.env, write = (text) => process.stdout.write(text) } = {}) {
  const out = (text) => write(mask(text, env.DALUS_API_KEY))
  try {
    let parsed
    try {
      parsed = parseArgs({ args: argv, allowPositionals: true, options: { search: { type: 'string' }, model: { type: 'string' }, branch: { type: 'string' } } })
    } catch (error) {
      throw new ConfigError(`${error.message}. ${USAGE}`)
    }
    const { values, positionals } = parsed
    const [command] = positionals
    if (positionals.length !== 1 || !['models', 'list'].includes(command)) throw new ConfigError(USAGE)
    if (command === 'models') {
      const client = new Client({ url: env.DALUS_API_URL, apiKey: env.DALUS_API_KEY })
      const models = await client.pages('/api/v1/models', {}, 'models', Date.now() + client.readDeadlineMs)
      if (!models.every((m) => typeof m.modelId === 'string' && (m.name === undefined || typeof m.name === 'string'))) throw new DalusError('Dalus sent a model whose modelId or name is not text')
      for (const model of models) out(`${clean(model.modelId)}  ${clean(model.name ?? '')}\n`)
      return EXIT_OK
    }
    const dalus = Dalus.fromEnv({ ...env, DALUS_MODEL: values.model ?? env.DALUS_MODEL, DALUS_BRANCH: values.branch ?? env.DALUS_BRANCH })
    const snapshot = await dalus.snapshot()
    out(`# branch ${clean(snapshot.branch)}, revision ${clean(snapshot.revision)}\n`)
    const term = (values.search ?? '').toLowerCase()
    const rows = snapshot
      .parameters()
      .flatMap((p) => (p.parts.length ? p.parts : ['(no part)']).map((part) => [clean(part), clean(p.name), p]))
      .filter(([part, name]) => part.toLowerCase().includes(term) || name.toLowerCase().includes(term))
      .sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]) || a[2].id.localeCompare(b[2].id))
    for (const [part, name, p] of rows) {
      const status = { null: '', nonFinite: '', stale: '  (stale)', tooDeep: '' }[p.status] ?? `  (valueStatus ${clean(p.status)})`
      out(`${part} / ${name} = ${clean(p.quantity)}${status}\n`)
    }
    return EXIT_OK
  } catch (error) {
    if (!(error instanceof DalusError)) throw error
    out(`error: ${clean(error.message)}\n`)
    return EXIT_ERROR
  }
}

/** Whether the module at this URL is the script Node was started with, also through a symlinked file or
 * folder (macOS /tmp, CI workspaces): comparing the URL with process.argv[1] alone would never run main. */
export function isMainModule(url) {
  try {
    return Boolean(process.argv[1]) && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(url))
  } catch {
    return false
  }
}

if (isMainModule(import.meta.url)) {
  try {
    process.exitCode = await main()
  } catch (error) {
    // An unexpected error is an error, exit 2, never mistaken for a FAIL (Node's own exit code would be 1).
    process.stdout.write(`error: ${clean(mask(error?.stack ?? error, process.env.DALUS_API_KEY))}\n`)
    process.exitCode = 2
  }
}
