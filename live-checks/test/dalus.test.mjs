import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdtemp, rm, symlink } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, test } from 'node:test'

import { AmbiguousName, ApiError, ConfigError, Dalus, DalusError, NotFound, StaleValue, UnitMismatch, clean, main, showNumber } from '../lib/dalus.mjs'
import { API_KEY, FakeDalus, cubesat } from './fake-dalus.mjs'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')

let fake, ids, slept

beforeEach(async () => {
  fake = await new FakeDalus().start()
  ids = cubesat(fake)
  slept = []
})
afterEach(() => fake.stop())

const dalus = (options = {}) => new Dalus({ url: fake.url, apiKey: API_KEY, model: fake.modelId, sleep: async (s) => slept.push(s), ...options })
const read = (options) => dalus(options).snapshot()
const env = (extra = {}) => ({ DALUS_API_URL: fake.url, DALUS_API_KEY: API_KEY, DALUS_MODEL: fake.modelId, ...extra })

async function cli(argv, extra) {
  let out = ''
  const code = await main(argv, { env: env(extra), write: (text) => (out += text) })
  return { code, out }
}

describe('lookups', () => {
  test('reads a parameter by part and name', async () => {
    const snap = await read()
    const p = snap.parameter({ name: 'max_depth_of_discharge', part: 'Power subsystem' })
    assert.deepEqual([p.value, p.unit, p.prefix, p.name, p.part, p.id], [30, 'percentage', null, 'max_depth_of_discharge', 'Power subsystem', ids.maxDod])
    assert.equal(snap.revision, fake.revision())
    assert.equal(snap.branchId, fake.main)
    assert.equal(p.revision, fake.revision())
  })

  test('a unique name needs no part', async () => {
    assert.equal((await read()).parameter({ name: 'max_mass' }).value, 4)
  })

  test('the same name in two parts is refused without a part', async () => {
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'power' }), (e) => e instanceof AmbiguousName && /Payload/.test(e.message) && /Avionics/.test(e.message))
  })

  test('the part picks one of two same-named variables, by label or id', async () => {
    const snap = await read()
    assert.equal(snap.parameter({ name: 'power', part: 'Payload' }).value, 18)
    assert.equal(snap.parameter({ name: 'power', part: ids.avionics }).value, 9)
  })

  test('two parts with one label are refused and their ids work', async () => {
    const second = fake.addPart('Payload')
    fake.addVariable('power', 4, 'watt', null, second)
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'power', part: 'Payload' }), (e) => e instanceof AmbiguousName && e.message.includes(second))
    assert.equal(snap.parameter({ name: 'power', part: second }).value, 4)
  })

  test('a part labelled with another part\'s id makes that id ambiguous', async () => {
    const impostor = fake.addPart(ids.avionics)
    fake.addVariable('power', 60, 'watt', null, impostor)
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'power', part: ids.avionics }), (e) => e instanceof AmbiguousName && /rename that part/.test(e.message))
  })

  test('an unknown name suggests close ones', async () => {
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'max_depth_of_dischrge' }), (e) => e instanceof NotFound && e.message.includes('max_depth_of_discharge'))
  })

  test('a name in another part is not found in this one, and says where it is', async () => {
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'max_mass', part: 'Payload' }), (e) => e instanceof NotFound && e.message.includes('Launch'))
  })

  test('an unknown part lists the parts', async () => {
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'power', part: 'Thermal' }), (e) => e instanceof NotFound && e.message.includes('Avionics'))
  })

  test('by id, and an id with a part that does not own it is refused', async () => {
    const snap = await read()
    assert.equal(snap.parameter({ id: ids.avionicsPower }).part, 'Avionics')
    assert.throws(() => snap.parameter({ id: 'no-such-id' }), NotFound)
    assert.throws(() => snap.parameter({ id: ids.payloadPower, part: 'Avionics' }), NotFound)
    assert.throws(() => snap.parameter({ id: ids.payloadPower, name: 'power' }), TypeError)
  })

  test('a uuid names a part by id only', async () => {
    const label = '11111111-2222-4333-8444-555555555555'
    fake.addVariable('x', 1, null, null, fake.addPart(label))
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'x', part: label }), NotFound)
  })

  test('attribute ids that dangle are skipped; ids that are not text are an error', async () => {
    fake.parts[1].attributeIds.push('gone')
    assert.equal((await read()).parameter({ name: 'power', part: 'Payload' }).value, 18)
    fake.parts[1].attributeIds.push({ id: 'bad' })
    await assert.rejects(read(), /attributeIds/)
  })

  test('a variable owned by two parts is one parameter', async () => {
    fake.parts[0].attributeIds.push(ids.payloadPower)
    const snap = await read()
    const p = snap.parameter({ name: 'power', part: 'Power subsystem' })
    assert.equal(p.id, ids.payloadPower)
    assert.deepEqual(p.parts, ['Power subsystem', 'Payload'])
  })
})

describe('units and value status', () => {
  test('a matching unit and prefix pass; a different unit or prefix is refused', async () => {
    const snap = await read()
    assert.equal(snap.parameter({ name: 'max_mass', unit: 'gram', prefix: 'kilo' }).value, 4)
    assert.throws(() => snap.parameter({ name: 'max_mass', unit: 'gram' }), (e) => e instanceof UnitMismatch && /4 kilo gram/.test(e.message))
    assert.throws(() => snap.parameter({ name: 'max_mass', unit: 'pound', prefix: 'kilo' }), UnitMismatch)
  })

  test('no unit given means no check; unit null means no unit', async () => {
    fake.addVariable('ratio', 0.5, null, null, ids.power)
    const snap = await read()
    assert.equal(snap.parameter({ name: 'max_mass' }).value, 4)
    assert.equal(snap.parameter({ name: 'ratio', unit: null }).value, 0.5)
    assert.throws(() => snap.parameter({ name: 'max_mass', unit: null }), UnitMismatch)
    assert.throws(() => snap.parameter({ name: 'max_mass', prefix: 'kilo' }), TypeError)
  })

  test('a stale value is refused unless allowed', async () => {
    fake.variables.get(ids.dod).valueStatus = 'stale'
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'eclipse_depth_of_discharge' }), StaleValue)
    assert.equal(snap.parameter({ name: 'eclipse_depth_of_discharge', allowStale: true }).value, 13.125)
  })

  test('non-finite values arrive as numbers, in arrays too', async () => {
    fake.addVariable('inf', 'Infinity', null, null, null, { valueStatus: 'nonFinite' })
    fake.addVariable('arr', [1, '-Infinity', 'NaN'], null, null, null, { valueStatus: 'nonFinite' })
    fake.addVariable('text', 'Infinity')
    const snap = await read()
    assert.equal(snap.parameter({ name: 'inf' }).value, Infinity)
    const arr = snap.parameter({ name: 'arr' }).value
    assert.equal(arr[1], -Infinity)
    assert.ok(Number.isNaN(arr[2]))
    assert.equal(snap.parameter({ name: 'text' }).value, 'Infinity')
  })

  test('an unknown status is refused, a status that is not text is an error', async () => {
    fake.variables.get(ids.dod).valueStatus = 'pending'
    const snap = await read()
    assert.throws(() => snap.parameter({ name: 'eclipse_depth_of_discharge', allowStale: true }), (e) => e instanceof DalusError && /does not know/.test(e.message))
    fake.variables.get(ids.dod).valueStatus = 3
    await assert.rejects(read(), /not text/)
  })

  test('a variable without unitName and prefix is an error', async () => {
    fake.variables.get(ids.dod).prefix = undefined
    await assert.rejects(read(), /without unitName and prefix/)
  })

  test('a caller changing an array value does not change the next lookup', async () => {
    fake.addVariable('arr', [1, 2])
    const snap = await read()
    snap.parameter({ name: 'arr' }).value.push(3)
    assert.deepEqual(snap.parameter({ name: 'arr' }).value, [1, 2])
  })
})

describe('one consistent read', () => {
  test('reads parts then variables with the largest page size', async () => {
    await read()
    const reads = fake.modelReads()
    assert.equal(reads.length, 2)
    assert.match(reads[0], /collections=parts/)
    assert.match(reads[1], /collections=variables/)
    assert.match(reads[0], /limit=500/)
  })

  test('pages are followed', async () => {
    fake.maxPageSize = 2
    const snap = await read()
    assert.equal(snap.parameters().length, fake.variables.size)
  })

  test('an edit between the parts and the variables restarts the read', async () => {
    fake.editAfterReads = [1, 1]
    fake.editAction = () => (fake.variables.get(ids.payloadPower).value = 60)
    const snap = await read()
    assert.equal(snap.parameter({ name: 'power', part: 'Payload' }).value, 60)
    assert.equal(snap.revision, fake.revision())
    assert.equal(fake.modelReads().length, 4)
  })

  test('an edit between variable pages restarts the read', async () => {
    fake.maxPageSize = 3
    fake.editAfterReads = [3, 1] // parts take reads 1-2, the edit lands after the first variables page
    fake.editAction = () => (fake.variables.get(ids.maxMass).value = 5)
    const snap = await read()
    assert.equal(snap.parameter({ name: 'max_mass' }).value, 5)
    assert.equal(snap.revision, fake.revision())
  })

  test('a model that never holds still is an error after bounded attempts', async () => {
    fake.editAfterReads = [1, 100]
    await assert.rejects(read(), /kept changing/)
    assert.equal(fake.modelReads().length, 8)
  })

  test('a nextOffset that skips elements is an error', async () => {
    fake.maxPageSize = 2
    fake.skipOnNextOffset = 1
    await assert.rejects(read(), /nextOffset/)
  })

  test('an empty later page is an error, not the end', async () => {
    fake.maxPageSize = 2
    fake.emptyLastPage = true
    await assert.rejects(read(), /empty page/)
  })

  test('an empty page with a nextOffset is an error, not a loop', async () => {
    fake.emptyPageWithNext = true
    await assert.rejects(read(), /nextOffset/)
  })

  test('malformed responses are errors', async () => {
    fake.omitRevision = true
    await assert.rejects(read(), /without a revision/)
    fake.omitRevision = false
    fake.dropCollectionKey = true
    await assert.rejects(read(), /no list of objects under "parts"/)
    fake.dropCollectionKey = false
    fake.duplicateVariable = ids.maxMass
    await assert.rejects(read(), /more than once/)
    fake.duplicateVariable = null
    fake.variables.get(ids.maxMass).id = undefined
    await assert.rejects(read(), /without an id/)
  })

  test('a body that is not JSON, or not an object, is an error', async () => {
    fake.rawBody = '<html>'
    await assert.rejects(read(), /not JSON/)
    fake.rawBody = '[1]'
    await assert.rejects(read(), /not a JSON object/)
  })

  test('a response nested too deep is refused', async () => {
    fake.rawBody = '{"x":' + '['.repeat(200) + ']'.repeat(200) + '}'
    await assert.rejects(read(), /nested deeper/)
  })
})

describe('branch and transport', () => {
  test('a branch by slug or id, and an unknown branch lists them', async () => {
    assert.equal((await read({ branch: 'release-1' })).branchId, fake.branches[1].branchId)
    assert.equal((await read({ branch: fake.branches[1].branchId })).branch, fake.branches[1].branchId)
    await assert.rejects(read({ branch: 'nope' }), (e) => e instanceof NotFound && e.message.includes('release-1'))
  })

  test('reads the named branch', async () => {
    fake.branchParts[fake.branches[1].branchId] = [{ id: 'p', label: 'Other', attributeIds: [ids.maxMass] }]
    const snap = await read({ branch: 'release-1' })
    assert.equal(snap.parameter({ name: 'max_mass' }).part, 'Other')
    assert.match(fake.modelReads()[0], new RegExp('branchId=' + fake.branches[1].branchId))
  })

  test('429 and 503 are retried after Retry-After, a bounded number of times', async () => {
    fake.rateLimits = 2
    fake.retryAfter = '7'
    await read()
    assert.deepEqual(slept, [7, 7])
    fake.unavailable = 10
    await assert.rejects(read(), (e) => e instanceof ApiError && e.status === 503)
  })

  test('a Retry-After that is not a number waits 5 seconds; a huge one is capped', async () => {
    fake.rateLimits = 1
    fake.retryAfter = 'soon'
    await read()
    fake.rateLimits = 1
    fake.retryAfter = '99999'
    await read()
    assert.deepEqual(slept, [5, 60])
  })

  test('a wrong key is an api error that never shows the key', async () => {
    fake.echoKeyInErrors = true
    await assert.rejects(read({ apiKey: API_KEY + 'x' }), (e) => e instanceof ApiError && e.status === 401 && !e.message.includes(API_KEY) && e.message.includes('req-unauthorized'))
  })

  test('a gateway echoing the key in an error is masked', async () => {
    fake.echoKeyInErrors = true
    fake.unavailable = 10
    await assert.rejects(read(), (e) => !e.message.includes(API_KEY) && e.message.includes('***'))
  })

  test('a non-JSON error body is masked before it is cut, so no part of the key shows', async () => {
    fake.rawErrorBody = 'x'.repeat(190) + API_KEY
    fake.apiKey = 'another-key' // the server refuses ours and echoes it across character 200
    await assert.rejects(read(), (e) => e instanceof ApiError && !e.message.includes(API_KEY.slice(0, 10)) && !e.message.includes('k3y'))
  })

  test('a server that pages forever stops at the deadline of the whole read', async () => {
    fake.endlessPages = true
    await assert.rejects(read({ readDeadlineMs: 300 }), (e) => e instanceof DalusError && /reading the model took more than 0.3 seconds/i.test(e.message))
  })

  test('a branch slug or model name that is not text is an error, not a crash', async () => {
    fake.branches[1].slug = { toString: 1 }
    await assert.rejects(read({ branch: 'nope' }), (e) => e instanceof DalusError && /slug/.test(e.message))
    fake.modelName = { toString: 1 }
    const { code, out } = await cli(['models'])
    assert.equal(code, 2)
    assert.match(out, /^error: .*name/)
  })

  test('a branch listing with one branchId twice is an error', async () => {
    fake.branches.push({ ...fake.branches[0], slug: 'copy' })
    await assert.rejects(read(), (e) => e instanceof DalusError && /branchId more than once/.test(e.message))
  })

  test('a Retry-After that would pass the read deadline stops now instead of sleeping', async () => {
    fake.rateLimits = 1
    fake.retryAfter = '30'
    await assert.rejects(read({ readDeadlineMs: 1000 }), /reading the model took more than 1 seconds/i)
    assert.deepEqual(slept, [])
  })

  test('a response that is not valid UTF-8 is an error', async () => {
    fake.rawBody = Buffer.from([0x7b, 0x22, 0xff, 0x22, 0x3a, 0x31, 0x7d]) // {"\xff":1}
    await assert.rejects(read(), (e) => e instanceof DalusError && /UTF-8/.test(e.message))
  })

  test('a page holding more elements than the limit asked for is an error', async () => {
    for (let i = 0; i < 500; i += 1) fake.addPart(`extra ${i}`)
    fake.ignoreLimit = true
    await assert.rejects(read(), (e) => e instanceof DalusError && /more than the 500/.test(e.message))
  })

  test('attributeIds may be absent, but null is an error', async () => {
    fake.addVariable('loose', 1)
    delete fake.parts[5].attributeIds
    assert.equal((await read()).parameter({ name: 'loose' }).value, 1)
    fake.parts[0].attributeIds = null
    await assert.rejects(read(), (e) => e instanceof DalusError && /attributeIds/.test(e.message))
  })

  test('showNumber keeps the largest double instead of rounding it to Infinity', () => {
    assert.equal(showNumber(Number.MAX_VALUE), String(Number.MAX_VALUE))
    assert.equal(showNumber(-Number.MAX_VALUE), String(-Number.MAX_VALUE))
    assert.equal(showNumber(3.6000000000000005), '3.6')
  })

  test('an empty or non-text revision is an error', async () => {
    for (const revision of ['', 7]) {
      fake.revisionOverride = revision
      await assert.rejects(read(), (e) => e instanceof DalusError && /revision/.test(e.message), String(revision))
    }
  })

  test('a successful read must be 200 exactly', async () => {
    fake.successStatus = 206
    await assert.rejects(read(), (e) => e instanceof DalusError && /206/.test(e.message))
  })

  test('a body that is not JSON is named without quoting it, so no part of the key shows', async () => {
    fake.rawBody = API_KEY.slice(0, 20) + ' trailing'
    await assert.rejects(read(), (e) => e instanceof DalusError && /not JSON/.test(e.message) && !e.message.includes('k3y'))
  })

  test('a redirect is refused and the key does not follow it', async () => {
    const other = await new FakeDalus().start()
    try {
      fake.redirectTo = other.url
      await assert.rejects(read(), (e) => e instanceof ConfigError && /redirect/.test(e.message))
      assert.equal(other.requests.length, 0)
    } finally {
      await other.stop()
    }
  })

  test('a response that never ends hits the deadline', async () => {
    fake.dripMs = 50
    await assert.rejects(read({ responseDeadlineMs: 200 }), /more than 0.2 seconds/)
  })

  test('plain http is refused except for loopback, and only an origin is accepted', () => {
    assert.throws(() => new Dalus({ url: 'http://app.dalus.io', apiKey: API_KEY, model: 'm' }), ConfigError)
    for (const url of ['https://[::1', 'https://', 'https://:443', 'https://eu.app.dalus.io\u200b', 'https://app..dalus.io', 'https://-x.dalus.io',
      'https://x.io:0', 'https://x.io:99999', 'https://x.io/api', 'https://[zz::1]', 'https://user@x.io', 'https://x.io?a']) {
      assert.throws(() => new Dalus({ url, apiKey: API_KEY, model: 'm' }), ConfigError, url)
    }
    for (const url of ['https://eu.app.dalus.io', 'https://app.dalus.io/', 'https://10.0.0.1:8443', 'https://[::1]', 'http://localhost:3000', 'http://[::1]:80']) {
      assert.doesNotThrow(() => new Dalus({ url, apiKey: API_KEY, model: 'm' }), url)
    }
  })

  test('missing or malformed settings are config errors', () => {
    assert.throws(() => Dalus.fromEnv({}), ConfigError)
    assert.throws(() => Dalus.fromEnv(env({ DALUS_API_KEY: 'a b' })), /DALUS_API_KEY/)
    assert.throws(() => Dalus.fromEnv(env({ DALUS_MODEL: '' })), /DALUS_MODEL/)
    assert.throws(() => Dalus.fromEnv(env({ DALUS_MODEL: 'a b' })), /DALUS_MODEL/)
    assert.equal(Dalus.fromEnv(env()).branch, 'main')
    assert.equal(Dalus.fromEnv(env({ DALUS_BRANCH: 'release-1' })).branch, 'release-1')
  })
})

describe('command line', () => {
  test('models', async () => {
    const { code, out } = await cli(['models'])
    assert.equal(code, 0)
    assert.match(out, new RegExp(fake.modelId + '  Cubesat bus'))
  })

  test('list shows part / name = value prefix unit, with --search', async () => {
    let { code, out } = await cli(['list'])
    assert.equal(code, 0)
    assert.match(out, /^# branch main, revision [0-9a-f]+$/m)
    assert.match(out, /^Launch \/ max_mass = 4 kilo gram$/m)
    assert.match(out, /^Payload \/ power = 18 watt$/m)
    ;({ out } = await cli(['list', '--search', 'MASS']))
    assert.doesNotMatch(out, /power/)
    assert.match(out, /Structure \/ mass = 1.1 kilo gram/)
  })

  test('list marks stale values and escapes control characters', async () => {
    fake.variables.get(ids.dod).valueStatus = 'stale'
    fake.addVariable('evil\n\u001b[31mname', 1, null, null, ids.power)
    const { out } = await cli(['list'])
    assert.match(out, /eclipse_depth_of_discharge = 13.125 percentage {2}\(stale\)/)
    assert.ok(out.includes('evil\\u000a\\u001b[31mname'))
    assert.ok(!out.includes('\u001b'))
  })

  test('errors exit 2 and never print the key', async () => {
    fake.echoKeyInErrors = true
    const { code, out } = await cli(['list'], { DALUS_API_KEY: API_KEY + 'x' })
    assert.equal(code, 2)
    assert.match(out, /^error: 401 unauthorized/)
    assert.ok(!out.includes(API_KEY))
  })

  test('an unknown command is an error', async () => {
    const { code, out } = await cli(['frobnicate'])
    assert.equal(code, 2)
    assert.match(out, /usage/)
  })

  test('the command line runs when started through a symlinked file or folder', async () => {
    const links = await mkdtemp(join(tmpdir(), 'live-checks-links-'))
    try {
      await symlink(ROOT, join(links, 'folder'))
      await symlink(join(ROOT, 'lib', 'dalus.mjs'), join(links, 'dalus.mjs'))
      const run = promisify(execFile)
      const env = { PATH: process.env.PATH, DALUS_API_URL: fake.url, DALUS_API_KEY: API_KEY, DALUS_MODEL: fake.modelId }
      for (const script of [join(links, 'folder', 'lib', 'dalus.mjs'), join(links, 'dalus.mjs')]) {
        const { stdout } = await run(process.execPath, [script, 'models'], { env })
        assert.match(stdout, new RegExp(fake.modelId), script)
      }
    } finally {
      await rm(links, { recursive: true, force: true })
    }
  })

  test('clean escapes control characters and keeps spaces', () => {
    assert.equal(clean('a b\u0000\u2028\ud800'), 'a b\\u0000\\u2028\\ud800')
  })
})
