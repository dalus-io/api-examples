// A small in-memory stand-in for the Dalus public API (v1), for this example's own tests.
//
// It follows the read contract as far as the example uses it: bearer keys, the model and branch
// listings, single-collection reads paged with `limit` and `nextOffset`, a branch `revision` that
// changes with every edit, parts that own variables through `attributeIds`, and `valueStatus`.

import { createHash, randomUUID } from 'node:crypto'
import { createServer } from 'node:http'

export const API_KEY = 'dal_' + 'k3yThatShouldNeverAppearInAnyOutput'

export class FakeDalus {
  constructor() {
    this.modelId = randomUUID()
    this.branches = [
      { branchId: randomUUID(), name: 'main', slug: 'main', status: 'active' },
      { branchId: randomUUID(), name: 'Release 1', slug: 'release-1', status: 'frozen' },
    ]
    this.main = this.branches[0].branchId
    this.parts = []
    this.variables = new Map()
    this.version = 0
    this.requests = []
    // Test hooks
    this.maxPageSize = 500
    this.editAfterReads = null // [n, times]: an edit lands after the n-th model read, `times` times
    this.editAction = null // what a scheduled edit changes, beyond the revision
    this.rateLimits = 0 // answer this many requests with 429
    this.unavailable = 0 // answer this many requests with 503
    this.retryAfter = '0'
    this.redirectTo = null
    this.echoKeyInErrors = false // a broken gateway that quotes the Authorization header back
    this.emptyLastPage = false // the page after the first is empty and final
    this.emptyPageWithNext = false // an empty page that still has nextOffset
    this.skipOnNextOffset = 0 // nextOffset jumps past this many elements
    this.omitRevision = false
    this.dropCollectionKey = false
    this.duplicateVariable = null // a variable id sent twice
    this.rawBody = null // send this text as every 200 body
    this.dripMs = null // send each response one byte at a time, this far apart
    this.branchParts = {} // branchId -> parts that differ from main
    this.apiKey = API_KEY // the key this server accepts
    this.rawErrorBody = null // send this text as every error body
    this.endlessPages = false // every model read names a next page, forever
    this.modelName = 'Cubesat bus'
    this.revisionOverride = undefined // send this revision on every model read
    this.successStatus = null // answer reads with this 2xx status instead of 200
    this.ignoreLimit = false // a broken server: one page holds every element, past the limit asked for
  }

  addPart(label, id = randomUUID()) {
    this.parts.push({ id, label, attributeIds: [] })
    return id
  }

  addVariable(name, value, unitName = null, prefix = null, part = null, extra = {}) {
    const id = extra.id ?? randomUUID()
    const variable = { id, name, unitName, prefix, ...extra }
    if (value !== undefined) variable.value = value
    this.variables.set(id, variable)
    if (part) this.parts.find((p) => p.id === part).attributeIds.push(id)
    return id
  }

  setValue(id, value) {
    this.variables.get(id).value = value
    this.version += 1
  }

  revision() {
    const state = JSON.stringify([[...this.variables.values()], this.parts, this.branchParts, this.version])
    return createHash('sha256').update(state).digest('hex').slice(0, 16)
  }

  modelReads() {
    return this.requests.filter((path) => path.startsWith(`/api/v1/models/${this.modelId}?`))
  }

  async start() {
    this.server = createServer((req, res) => this.handle(req, res))
    await new Promise((resolve) => this.server.listen(0, '127.0.0.1', resolve))
    this.url = `http://127.0.0.1:${this.server.address().port}`
    return this
  }

  async stop() {
    this.server.closeAllConnections()
    await new Promise((resolve) => this.server.close(resolve))
  }

  send(res, status, body, headers = {}) {
    if (this.omitRevision && body && typeof body === 'object') delete body.revision
    if (this.revisionOverride !== undefined && body && typeof body === 'object' && 'revision' in body) body.revision = this.revisionOverride
    if (status === 200 && this.successStatus) status = this.successStatus
    const data = Buffer.from(this.rawBody !== null && status === 200 ? this.rawBody : JSON.stringify(body))
    res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': data.length, ...headers })
    if (this.dripMs === null) return res.end(data)
    let i = 0
    const drip = () => {
      if (res.destroyed) return
      if (i >= data.length) return res.end()
      res.write(data.subarray(i, i + 1))
      i += 1
      setTimeout(drip, this.dripMs)
    }
    drip()
  }

  error(req, res, status, code, message, headers) {
    if (this.rawErrorBody !== null) {
      res.writeHead(status, { 'Content-Length': Buffer.byteLength(this.rawErrorBody), ...headers })
      return res.end(this.rawErrorBody)
    }
    if (this.echoKeyInErrors) message += ` (got Authorization: ${req.headers.authorization})`
    this.send(res, status, { code, message, requestId: 'req-' + code }, headers)
  }

  handle(req, res) {
    this.requests.push(req.url)
    if (this.redirectTo) {
      res.writeHead(302, { Location: this.redirectTo + req.url, 'Content-Length': 0 })
      return res.end()
    }
    if (req.headers.authorization !== 'Bearer ' + this.apiKey) return this.error(req, res, 401, 'unauthorized', 'Invalid API key')
    if (this.unavailable > 0) {
      this.unavailable -= 1
      return this.error(req, res, 503, 'service_unavailable', 'Try again', { 'Retry-After': this.retryAfter })
    }
    if (this.rateLimits > 0) {
      this.rateLimits -= 1
      return this.error(req, res, 429, 'rate_limited', 'API rate limit exceeded', { 'Retry-After': this.retryAfter })
    }
    const url = new URL(req.url, 'http://fake')
    const query = Object.fromEntries(url.searchParams)
    const path = url.pathname.split('/').filter(Boolean)
    if (path.join('/') === 'api/v1/models') {
      return this.send(res, 200, { models: [{ modelId: this.modelId, name: this.modelName, slug: 'cubesat-bus' }] })
    }
    if (path.length === 5 && path[4] === 'branches') {
      if (path[3] !== this.modelId) return this.error(req, res, 404, 'not_found', 'Model not found')
      const offset = Number(query.offset ?? 0)
      const body = { modelId: this.modelId, branches: this.branches.slice(offset, offset + 1) }
      if (offset + 1 < this.branches.length) body.nextOffset = offset + 1
      return this.send(res, 200, body)
    }
    if (path.length === 4 && path.slice(0, 3).join('/') === 'api/v1/models') {
      if (path[3] !== this.modelId) return this.error(req, res, 404, 'not_found', 'Model not found')
      if (!this.branches.some((b) => b.branchId === query.branchId)) return this.error(req, res, 404, 'not_found', 'Branch not found')
      const collection = query.collections
      if (collection !== 'parts' && collection !== 'variables') return this.error(req, res, 400, 'invalid_request', 'One collection at a time')
      const limit = Number(query.limit ?? 100)
      if (limit > 500) return this.error(req, res, 400, 'invalid_request', 'limit is at most 500')
      const items = collection === 'parts' ? (this.branchParts[query.branchId] ?? this.parts) : [...this.variables.values()]
      const offset = Number(query.offset ?? 0)
      const size = this.ignoreLimit ? Infinity : Math.min(limit, this.maxPageSize)
      let body = { revision: this.revision(), model: { [collection]: items.slice(offset, offset + size) } }
      if (offset + size < items.length) body.nextOffset = offset + size + this.skipOnNextOffset
      if (this.emptyLastPage && offset > 0) {
        body.model[collection] = []
        delete body.nextOffset
      }
      if (this.emptyPageWithNext) {
        body.model[collection] = []
        body.nextOffset = offset + 1
      }
      if (this.duplicateVariable && collection === 'variables') {
        body.model.variables.push({ ...this.variables.get(this.duplicateVariable), name: 'twin' })
      }
      if (this.dropCollectionKey) body.model = {}
      if (this.endlessPages) {
        body.model[collection] = collection === 'parts' ? [{ id: `p${offset}`, label: 'x', attributeIds: [] }] : [{ id: `v${offset}`, name: 'x', unitName: null, prefix: null }]
        body.nextOffset = offset + 1
      }
      body = JSON.parse(JSON.stringify(body)) // answered from the state before any scheduled edit
      if (this.editAfterReads) {
        const [n, times] = this.editAfterReads
        if (this.modelReads().length >= n && times > 0) {
          this.version += 1
          this.editAction?.()
          this.editAfterReads = [this.modelReads().length + 1, times - 1]
        }
      }
      return this.send(res, 200, body)
    }
    this.error(req, res, 404, 'not_found', 'Not found')
  }
}

/** The cubesat model the example checks.json is written for. */
export function cubesat(fake) {
  const ids = {}
  ids.power = fake.addPart('Power subsystem')
  ids.payload = fake.addPart('Payload')
  ids.avionics = fake.addPart('Avionics')
  ids.structure = fake.addPart('Structure')
  ids.comms = fake.addPart('Communications')
  ids.launch = fake.addPart('Launch')
  ids.dod = fake.addVariable('eclipse_depth_of_discharge', 13.125, 'percentage', null, ids.power)
  ids.maxDod = fake.addVariable('max_depth_of_discharge', 30, 'percentage', null, ids.power)
  ids.solar = fake.addVariable('solar_array_power', 36, 'watt', null, ids.power)
  ids.powerMass = fake.addVariable('mass', 0.9, 'gram', 'kilo', ids.power)
  ids.payloadPower = fake.addVariable('power', 18, 'watt', null, ids.payload)
  ids.payloadMass = fake.addVariable('mass', 1.2, 'gram', 'kilo', ids.payload)
  ids.dataVolume = fake.addVariable('daily_data_volume', 850, 'byte', 'mega', ids.payload)
  ids.avionicsPower = fake.addVariable('power', 9, 'watt', null, ids.avionics)
  ids.avionicsMass = fake.addVariable('mass', 0.4, 'gram', 'kilo', ids.avionics)
  ids.structureMass = fake.addVariable('mass', 1.1, 'gram', 'kilo', ids.structure)
  ids.downlink = fake.addVariable('daily_downlink_capacity', 1200, 'byte', 'mega', ids.comms)
  ids.maxMass = fake.addVariable('max_mass', 4, 'gram', 'kilo', ids.launch)
  return ids
}
