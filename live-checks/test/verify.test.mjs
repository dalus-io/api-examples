import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { cp, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

import { escapeXml, main, markdownCode, parseChecks } from '../verify.mjs'
import { API_KEY, FakeDalus, cubesat } from './fake-dalus.mjs'

const HERE = dirname(fileURLToPath(import.meta.url))
const EXAMPLE = join(HERE, '..', 'checks.json')
const NOW = new Date('2026-12-22T10:00:00Z')

let fake, ids, dir

beforeEach(async () => {
  fake = await new FakeDalus().start()
  ids = cubesat(fake)
  dir = await mkdtemp(join(tmpdir(), 'live-checks-'))
})
afterEach(async () => {
  await fake.stop()
  await rm(dir, { recursive: true, force: true })
})

const env = (extra = {}) => ({ DALUS_API_URL: fake.url, DALUS_API_KEY: API_KEY, DALUS_MODEL: fake.modelId, ...extra })
const ref = (part, name, unit, prefix) => ({ part, name, unit, ...(prefix ? { prefix } : {}) })
const massCheck = (extra = {}) => ({
  id: 'MASS-01',
  title: 'Total mass under the launch allowance',
  value: { sum: ['Power subsystem', 'Payload', 'Avionics', 'Structure'].map((p) => ref(p, 'mass', 'gram', 'kilo')) },
  op: '<=',
  limit: ref('Launch', 'max_mass', 'gram', 'kilo'),
  ...extra,
})
const powerCheck = (extra = {}) => ({
  id: 'PWR-02',
  title: 'Sunlit load within the solar array output',
  value: { sum: [ref('Payload', 'power', 'watt'), ref('Avionics', 'power', 'watt')] },
  op: '<=',
  limit: ref('Power subsystem', 'solar_array_power', 'watt'),
  ...extra,
})

/** The environment for a child process: PATH and what the test sets, never this runner's
 * GITHUB_STEP_SUMMARY or DALUS_* settings (this repository's own CI would post the fake run). */
const childEnv = (extra = {}) => ({ PATH: process.env.PATH, ...env(extra) })

/** Run verify with these checks (an object, or raw text); return the exit code, the log and every output file. */
async function verify(checks, { extra = {}, argv = [] } = {}) {
  const checksPath = join(dir, 'checks.json')
  if (checks !== undefined) await writeFile(checksPath, typeof checks === 'string' ? checks : JSON.stringify(checks))
  let log = ''
  const code = await main(['--checks', checks === undefined ? EXAMPLE : checksPath, '--report', join(dir, 'report.md'), '--junit', join(dir, 'out', 'junit.xml'), ...argv], {
    env: env(extra),
    write: (text) => (log += text),
    now: () => NOW,
    sleep: async () => {},
  })
  const read = (path) => readFile(path, 'utf8').catch(() => null)
  return { code, log, report: await read(join(dir, 'report.md')), junit: await read(join(dir, 'out', 'junit.xml')) }
}

/** The report with every code span removed: what a renderer could still turn into a link. */
const outsideCode = (md) => md.replace(/`[^`\n]*`/g, '')

const verdictOf = (log, id) => new RegExp(`^${id} .*\\b(PASS|FAIL|ERROR)\\b`, 'm').exec(log)?.[1]

describe('the example checks', () => {
  test('all four pass on the cubesat model, exit 0', async () => {
    const { code, log } = await verify()
    assert.equal(code, 0, log)
    for (const id of ['PWR-01', 'PWR-02', 'MASS-01', 'DATA-01']) assert.equal(verdictOf(log, id), 'PASS', id)
    assert.match(log, new RegExp(`model ${fake.modelId}, branch main, revision ${fake.revision()}`))
    assert.match(log, /4 checks: 4 passed, 0 failed, 0 errors/)
  })

  test('an engineer raising the payload power in Dalus fails the next run, exit 1', async () => {
    fake.setValue(ids.payloadPower, 30)
    const { code, log } = await verify()
    assert.equal(code, 1)
    assert.equal(verdictOf(log, 'PWR-02'), 'FAIL')
    assert.equal(verdictOf(log, 'MASS-01'), 'PASS')
    assert.match(log, /^PWR-02 .*39 watt +<= +36 watt +FAIL +-3 watt$/m)
  })
})

describe('verdicts', () => {
  test('margins: room under a <= limit, and float noise exactly at the limit passes', async () => {
    fake.setValue(ids.maxMass, 3.6) // 0.9 + 1.2 + 0.4 + 1.1 is 3.6000000000000005 in floating point
    const { code, log } = await verify({ checks: [massCheck()] })
    assert.equal(code, 0)
    assert.match(log, /^MASS-01 .*3\.6 kilo gram +<= +3\.6 kilo gram +PASS +0 kilo gram$/m)
  })

  test('each operator', async () => {
    const at = (op, extra) => massCheck({ id: `OP ${op}`, op, ...extra })
    fake.setValue(ids.maxMass, 3.6)
    const { log } = await verify({
      checks: [at('<='), at('<', { id: 'LT' }), at('>=', { id: 'GE' }), at('>', { id: 'GT' }), at('==', { id: 'EQ' }), powerCheck({ id: 'P-GT', op: '>' })],
    })
    assert.equal(verdictOf(log, 'OP <='), 'PASS')
    assert.equal(verdictOf(log, 'LT'), 'FAIL')
    assert.equal(verdictOf(log, 'GE'), 'PASS')
    assert.equal(verdictOf(log, 'GT'), 'FAIL')
    assert.equal(verdictOf(log, 'EQ'), 'PASS')
    assert.equal(verdictOf(log, 'P-GT'), 'FAIL')
  })

  test('== with a tolerance', async () => {
    const eq = (id, tolerance) => ({ id, title: 'Bus voltage', value: ref('Payload', 'power', 'watt'), op: '==', limit: { number: 18.4, unit: 'watt' }, tolerance })
    const { log } = await verify({ checks: [eq('WIDE', 0.5), eq('NARROW', 0.1)] })
    assert.match(log, /^WIDE .*PASS +0\.1 watt$/m)
    assert.match(log, /^NARROW .*FAIL +-0\.3 watt$/m)
  })

  test('a number limit with its unit', async () => {
    const { code } = await verify({ checks: [massCheck({ limit: { number: 4, unit: 'gram', prefix: 'kilo' } })] })
    assert.equal(code, 0)
  })
})

describe('floating point at the limit', () => {
  const ledger = () => {
    const part = fake.addPart('Ledger')
    for (const [name, value] of [['a', 0.1], ['b', 0.2], ['c', -0.3], ['one', 1.1]]) fake.addVariable(name, value, null, null, part)
  }
  const cancel = (id, op, names) => ({ id, title: 'Cancels out', value: { sum: names.map((n) => ref('Ledger', n, null)) }, op, limit: { number: 0, unit: null } })

  test('a sum that cancels to float noise is zero: > fails, >= and == pass, in any order', async () => {
    ledger()
    const orders = [['a', 'b', 'c'], ['c', 'b', 'a'], ['b', 'c', 'a']]
    const checks = orders.flatMap((names, i) => [cancel(`GT${i}`, '>', names), cancel(`GE${i}`, '>=', names), cancel(`EQ${i}`, '==', names)])
    const { log } = await verify({ checks })
    for (let i = 0; i < orders.length; i += 1) {
      assert.equal(verdictOf(log, `GT${i}`), 'FAIL', `GT${i}`)
      assert.equal(verdictOf(log, `GE${i}`), 'PASS', `GE${i}`)
      assert.equal(verdictOf(log, `EQ${i}`), 'PASS', `EQ${i}`)
    }
  })

  test('the order of the terms does not change the value or the verdict', async () => {
    const part = fake.addPart('Edge')
    const names = ['big', 'one', 'also_one', 'small']
    for (const [name, value] of [['big', 1e16], ['one', 1], ['also_one', 1], ['small', 10000]]) fake.addVariable(name, value, 'watt', null, part)
    const at = (id, order) => ({ id, title: 'Edge', value: { sum: order.map((n) => ref('Edge', n, 'watt')) }, op: '<=', limit: { number: 1e16, unit: 'watt' } })
    const { log } = await verify({ checks: [at('FWD', names), at('REV', [...names].reverse())] })
    const row = (id) => new RegExp(`^${id} +Edge +(.*)$`, 'm').exec(log)?.[1]
    assert.equal(verdictOf(log, 'FWD'), verdictOf(log, 'REV'))
    assert.equal(verdictOf(log, 'FWD'), 'FAIL') // 1e16 + 10002 is 10002 over, past the 10000 allowance
    assert.equal(row('FWD'), row('REV'))
  })

  test('the order of the terms never changes the noise allowance either', async () => {
    const part = fake.addPart('Tiny')
    const names = ['a', 'b', 'c', 'd']
    for (const [name, value] of [['a', 1.2], ['b', 0.1], ['c', -0.1], ['d', -1.2]]) fake.addVariable(name, value, 'watt', null, part)
    const at = (id, order) => ({ id, title: 'Tiny', value: { sum: order.map((n) => ref('Tiny', n, 'watt')) }, op: '<', limit: { number: 2.6e-12, unit: 'watt' } })
    const { log } = await verify({ checks: [at('ONE', ['a', 'b', 'c', 'd']), at('TWO', ['b', 'c', 'a', 'd'])] })
    assert.equal(verdictOf(log, 'ONE'), 'FAIL', log) // 0 vs 2.6e-12 is within the 2.6e-12 allowance: a tie, and a tie is not <
    assert.equal(verdictOf(log, 'TWO'), verdictOf(log, 'ONE'), log)
  })

  test('terms whose sizes overflow are an ERROR, never a PASS on an infinite allowance', async () => {
    const part = fake.addPart('Huge')
    fake.addVariable('up', 1.5e308, 'watt', null, part)
    fake.addVariable('down', -1e308, 'watt', null, part)
    const check = { id: 'BIG', title: 'Huge', value: { sum: [ref('Huge', 'up', 'watt'), ref('Huge', 'down', 'watt')] }, op: '<=', limit: { number: 36, unit: 'watt' } }
    const { code, log } = await verify({ checks: [check] })
    assert.equal(code, 2, log)
    assert.equal(verdictOf(log, 'BIG'), 'ERROR')
    assert.match(log, /too large/)
  })

  test('== exactly at the tolerance passes, and the tolerance is shown', async () => {
    ledger()
    const { log, report } = await verify({
      checks: [
        { id: 'EQ18', title: 'Payload power', value: ref('Payload', 'power', 'watt'), op: '==', limit: { number: 18.1, unit: 'watt' }, tolerance: 0.1 },
        { id: 'EQ1', title: 'One', value: ref('Ledger', 'one', null), op: '==', limit: { number: 1, unit: null }, tolerance: 0.1 },
      ],
    })
    assert.match(log, /^EQ18 .*18 watt +== ±0\.1 +18\.1 watt +PASS +0 watt$/m)
    assert.match(log, /^EQ1 .*PASS +0$/m)
    assert.match(report, /\| `== ±0\.1` \|/)
  })
})

describe('never PASS on a value it cannot trust', () => {
  const errorOf = async (checks, pattern) => {
    const { code, log } = await verify({ checks })
    assert.equal(code, 2, log)
    assert.equal(verdictOf(log, checks[0].id), 'ERROR')
    assert.match(log, pattern)
    return log
  }

  test('a unit or prefix changed in Dalus', async () => {
    fake.variables.get(ids.payloadMass).prefix = null
    await errorOf([massCheck()], /mass in Payload is 1\.2 gram in Dalus; expected kilo gram/)
  })

  test('a stale formula', async () => {
    fake.variables.get(ids.maxMass).valueStatus = 'stale'
    await errorOf([massCheck()], /could not recalculate max_mass/)
  })

  test('a non-finite value', async () => {
    Object.assign(fake.variables.get(ids.payloadMass), { value: 'Infinity', valueStatus: 'nonFinite' })
    await errorOf([massCheck()], /not a finite number/)
  })

  test('text, a list, no value, or true is not a number', async () => {
    for (const value of ['1.2', [1.2], undefined, true]) {
      if (value === undefined) delete fake.variables.get(ids.payloadMass).value
      else fake.variables.get(ids.payloadMass).value = value
      await errorOf([massCheck()], /not a finite number/)
    }
  })

  test('a finite number that Dalus marks nonFinite', async () => {
    fake.variables.get(ids.payloadMass).valueStatus = 'nonFinite'
    await errorOf([massCheck()], /marks it nonFinite/)
  })

  test('an ambiguous name', async () => {
    await errorOf([powerCheck({ value: { name: 'power', unit: 'watt' } })], /2 variables are called "power"/)
  })

  test('a name that is not there, with a suggestion', async () => {
    await errorOf([massCheck({ limit: ref('Launch', 'max_mas', 'gram', 'kilo') })], /Did you mean: max_mass/)
  })

  test('one variable counted twice in a sum', async () => {
    fake.parts.find((p) => p.label === 'Structure').attributeIds = [ids.payloadMass]
    await errorOf([massCheck()], /counts mass .* twice/)
  })

  test('a read error makes every check an ERROR, and the outputs still say so', async () => {
    fake.unavailable = 10
    const { code, log, report, junit } = await verify()
    assert.equal(code, 2)
    assert.match(log, /could not read Dalus: 503 service_unavailable/)
    for (const id of ['PWR-01', 'MASS-01']) assert.equal(verdictOf(log, id), 'ERROR')
    assert.match(report, /`[^`]*503 service_unavailable[^`]*`/)
    assert.match(junit, /<error message="could not read Dalus: [^"]*" type="ERROR">could not read Dalus: 503 service_unavailable/)
    assert.match(junit, /errors="4"/)
  })

  test('a model that keeps changing is a read error', async () => {
    fake.editAfterReads = [1, 100]
    const { code, log } = await verify()
    assert.equal(code, 2)
    assert.match(log, /kept changing/)
  })

  test('one bad check does not hide the others, and ERROR wins over FAIL in the exit code', async () => {
    fake.setValue(ids.payloadPower, 30)
    const { code, log } = await verify({ checks: [powerCheck(), massCheck({ limit: ref('Launch', 'nope', 'gram', 'kilo') }), massCheck({ id: 'MASS-02' })] })
    assert.equal(code, 2)
    assert.equal(verdictOf(log, 'PWR-02'), 'FAIL')
    assert.equal(verdictOf(log, 'MASS-01'), 'ERROR')
    assert.equal(verdictOf(log, 'MASS-02'), 'PASS')
    assert.match(log, /3 checks: 1 passed, 1 failed, 1 error/)
  })
})

describe('the checks file', () => {
  const problems = (checks) => parseChecks(JSON.stringify({ checks })).checks.map((c) => c.problem ?? null)

  test('the example file is valid', async () => {
    const parsed = parseChecks(await readFile(EXAMPLE, 'utf8'))
    assert.equal(parsed.problem, undefined)
    assert.deepEqual(parsed.checks.map((c) => [c.id, c.problem]), [['PWR-01', undefined], ['PWR-02', undefined], ['MASS-01', undefined], ['DATA-01', undefined]])
  })

  test('a file that is not JSON, has no checks, or an empty list stops the run before any read', async () => {
    for (const [text, pattern] of [['{', /not JSON/], ['[]', /"checks"/], ['{"checks": []}', /no checks/], ['{"checks": [], "x": 1}', /unknown field "x"/]]) {
      const { code, log, report, junit } = await verify(text)
      assert.equal(code, 2, text)
      assert.match(log, pattern)
      assert.match(report, pattern)
      assert.match(junit, /errors="1"/)
    }
    assert.equal(fake.requests.length, 0)
  })

  test('a checks file that is not valid UTF-8 stops the run', async () => {
    const text = JSON.stringify({ checks: [massCheck({ title: 'Total mass XX' })] })
    const bytes = Buffer.from(text)
    const at = bytes.indexOf('XX')
    bytes[at] = 0xff
    bytes[at + 1] = 0xfe
    await writeFile(join(dir, 'checks.json'), bytes)
    let log = ''
    const code = await main(['--checks', join(dir, 'checks.json'), '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { env: env(), write: (t) => (log += t), now: () => NOW })
    assert.equal(code, 2)
    assert.match(log, /not valid UTF-8/)
    assert.equal(fake.requests.length, 0)
  })

  test('a checks file problem is counted as an error in the log and the report headline', async () => {
    for (const text of ['{"checks": []}', '{']) {
      const { log, report } = await verify(text)
      for (const out of [log, report]) {
        assert.match(out, /checks file error/, text)
        assert.doesNotMatch(out, /0 errors/, text)
      }
    }
  })

  test('a missing file is an error', async () => {
    let log = ''
    const code = await main(['--checks', join(dir, 'none.json'), '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { env: env(), write: (t) => (log += t) })
    assert.equal(code, 2)
    assert.match(log, /cannot read the checks file/)
  })

  test('each problem is found, and is the check\'s own error', () => {
    const cases = [
      [massCheck({ op: '=<' }), /op must be one of/],
      [massCheck({ id: '' }), /id/],
      [massCheck({ title: 3 }), /title/],
      [massCheck({ tolerence: 1 }), /unknown field "tolerence"/],
      [massCheck({ tolerance: 1 }), /tolerance only with ==/],
      [massCheck({ op: '==', tolerance: -1 }), /tolerance/],
      [massCheck({ limit: 4 }), /state its unit/],
      [massCheck({ limit: { number: 4 } }), /unit/],
      [massCheck({ limit: { number: '4', unit: 'gram', prefix: 'kilo' } }), /number/],
      [massCheck({ limit: { name: 'max_mass', id: 'x', unit: 'gram', prefix: 'kilo' } }), /name or an id/],
      [massCheck({ limit: { name: 'max_mass', prefix: 'kilo' } }), /unit/],
      [massCheck({ limit: { name: 'max_mass', unit: 'gram', prefix: 'kilo', part: '' } }), /part/],
      [massCheck({ value: { sum: [] } }), /sum/],
      [massCheck({ value: { sum: [ref('Payload', 'mass', 'gram', 'kilo')], extra: 1 } }), /unknown field "extra"/],
      [massCheck({ limit: ref('Launch', 'max_mass', 'gram') }), /kilo gram.*gram.*no unit conversion/],
      [powerCheck({ value: { sum: [ref('Payload', 'power', 'watt'), ref('Avionics', 'power', 'watt', 'milli')] } }), /no unit conversion/],
      ['not an object', /object/],
    ]
    const valid = massCheck({ id: 'VALID' })
    for (const [check, pattern] of cases) assert.match(problems([check, valid])[0] ?? '', pattern, JSON.stringify(check))
    for (const [check] of cases) assert.equal(problems([check, valid])[1], null)
  })

  test('a key given twice in any object stops the run: JSON would keep only the last', async () => {
    const check = JSON.stringify(massCheck())
    const cases = [
      `{"checks": [], "checks": [${check}]}`,
      `{"checks": [${check.replace('"op":"<="', '"op":">=","op":"<="')}]}`,
      `{"checks": [${check.replace('"limit":{', '"limit":{"number":20,"number":40,')}]}`,
      `{"checks": [${check}], "\\u0063hecks": []}`,
    ]
    for (const text of cases) assert.match(parseChecks(text).problem ?? '', /given twice/, text)
    const fine = [
      `{"checks": [${check}, ${check.replace('MASS-01', 'MASS-02')}]}`,
      `{"checks": [${check.replace('Total mass', 'say \\"op\\": \\"<=\\", \\\\')}]}`,
      `{"checks": [${check.replace('"op":"<="', '"op":"<=","tags":["op","op"]')}]}`,
    ]
    for (const text of fine) assert.doesNotMatch(parseChecks(text).problem ?? '', /given twice/, text)
    const { code, log } = await verify(cases[2])
    assert.equal(code, 2)
    assert.match(log, /"number" given twice/)
  })

  test('an empty top-level key is an unknown field', () => {
    assert.match(parseChecks(JSON.stringify({ checks: [massCheck()], '': 1 })).problem ?? '', /unknown field ""/)
  })

  test('a duplicate id is a problem for the second check', () => {
    assert.match(problems([massCheck(), massCheck()])[1], /more than once/)
  })

  test('a problem check is an ERROR and the valid ones still run', async () => {
    const { code, log } = await verify({ checks: [massCheck({ op: '=<' }), powerCheck()] })
    assert.equal(code, 2)
    assert.equal(verdictOf(log, 'MASS-01'), 'ERROR')
    assert.equal(verdictOf(log, 'PWR-02'), 'PASS')
    assert.match(log, /checks\.json: op must be one of/)
  })
})

describe('outputs', () => {
  test('report.md has the model, branch, revision, time and a table', async () => {
    fake.setValue(ids.payloadPower, 30)
    const { report } = await verify()
    assert.match(report, new RegExp(`model \`${fake.modelId}\`, branch \`main\`, revision \`${fake.revision()}\`, read 2026-12-22T10:00:00.000Z`))
    assert.match(report, /^\| Check \| Title \| Value \| Op \| Limit \| Verdict \| Margin \|$/m)
    assert.match(report, /^\| `PWR-02` \| `Sunlit load within the solar array output` \| `39 watt` \| `<=` \| `36 watt` \| ❌ FAIL \| `-3 watt` \|$/m)
    assert.match(report, /Payload \/ power = 30 watt/)
  })

  test('GITHUB_STEP_SUMMARY gets the same markdown appended', async () => {
    const summary = join(dir, 'summary.md')
    await writeFile(summary, 'earlier step\n')
    const { report } = await verify(undefined, { extra: { GITHUB_STEP_SUMMARY: summary } })
    assert.equal(await readFile(summary, 'utf8'), 'earlier step\n' + report)
  })

  test('JUnit XML has one testcase per check, with failure and error elements', async () => {
    fake.setValue(ids.payloadPower, 30)
    fake.variables.get(ids.dataVolume).valueStatus = 'stale'
    const { junit, log, report } = await verify()
    for (const text of [junit, log, report]) assert.doesNotMatch(text, /undefined|null/)
    assert.match(junit, /<failure message="([^"]*)" type="FAIL">\1\nrequires value &lt;= limit; value 39 watt, limit 36 watt, margin -3 watt/)
    assert.match(junit, /<error message="([^"]*)" type="ERROR">\1\n/)
    assert.match(junit, /^<\?xml version="1.0" encoding="UTF-8"\?>/)
    assert.match(junit, /<testsuite name="Dalus checks" tests="4" failures="1" errors="1" skipped="0" timestamp="2026-12-22T10:00:00.000Z">/)
    assert.equal(junit.match(/<testcase /g).length, 4)
    assert.match(junit, /<testcase classname="dalus\.checks" name="PWR-02: Sunlit load within the solar array output"[^>]*>\s*<failure message="39 watt is not &lt;= 36 watt \(margin -3 watt\)"/)
    assert.match(junit, /<testcase classname="dalus\.checks" name="DATA-01: [^"]*"[^>]*>\s*<error message="Dalus could not recalculate daily_data_volume/)
    assert.match(junit, new RegExp(`<property name="revision" value="${fake.revision()}"/>`))
  })

  test('repeated check ids still give each JUnit testcase its own name', async () => {
    const { junit } = await verify({ checks: [massCheck(), massCheck()] })
    const names = [...junit.matchAll(/<testcase classname="dalus\.checks" name="([^"]*)"/g)].map((m) => m[1])
    assert.equal(names.length, 2)
    assert.equal(new Set(names).size, 2)
  })

  test('JUnit names are unique even when an appended number is itself taken', async () => {
    const checks = [massCheck({ id: 'A', title: 'B: C: D (#3)' }), massCheck({ id: 'A: B', title: 'C: D' }), massCheck({ id: 'A: B: C', title: 'D' })]
    const { junit } = await verify({ checks })
    const names = [...junit.matchAll(/<testcase classname="dalus\.checks" name="([^"]*)"/g)].map((m) => m[1])
    assert.equal(names.length, 3)
    assert.equal(new Set(names).size, 3, names.join(' / '))
  })

  test('JUnit names are unique as written, so a line break and the text \\u000a cannot collide', async () => {
    const { junit } = await verify({ checks: [massCheck({ id: 'a\nb', title: 'T' }), massCheck({ id: 'a\\u000ab', title: 'T' })] })
    const names = [...junit.matchAll(/<testcase classname="dalus\.checks" name="([^"]*)"/g)].map((m) => m[1])
    assert.equal(names.length, 2)
    assert.equal(new Set(names).size, 2, names.join(' / '))
  })

  test('text from the model or the checks file is never outside a code span, so no renderer can link it', async () => {
    const web = 'www.example.com https://x.example user@example.com'
    fake.parts.find((p) => p.label === 'Launch').label = web
    fake.variables.get(ids.maxMass).name = 'max_mass.example.net'
    const checks = [
      massCheck({ title: 'see www.example.com', limit: ref(web, 'max_mass.example.net', 'gram', 'kilo') }),
      massCheck({ id: 'NOPE', title: 'x', limit: ref('www.nowhere.example', 'max_mass', 'gram', 'kilo') }),
    ]
    const { report, log } = await verify({ checks })
    assert.equal(verdictOf(log, 'MASS-01'), 'PASS')
    assert.equal(verdictOf(log, 'NOPE'), 'ERROR')
    assert.match(report, /www\.example\.com/)
    assert.match(report, /www\.nowhere\.example/)
    assert.doesNotMatch(outsideCode(report), /example|nowhere/)
  })

  test('names from the model are escaped in markdown, XML and the log', async () => {
    const evil = 'a|b <script>&\n\u001b[31m*x*'
    fake.parts.find((p) => p.label === 'Launch').label = evil
    fake.variables.get(ids.maxMass).valueStatus = 'stale'
    const { log, report, junit } = await verify({ checks: [massCheck({ title: 'T | <b>', limit: ref(evil, 'max_mass', 'gram', 'kilo') })] })
    assert.ok(!log.includes('\u001b') && !report.includes('\u001b') && !junit.includes('\u001b'))
    assert.ok(report.includes('| `T ∣ <b>` |'))
    assert.ok(report.includes('a|b <script>&\\u000a\\u001b[31m*x*'))
    assert.doesNotMatch(outsideCode(report), /script|<b>/)
    assert.ok(junit.includes('a|b &lt;script&gt;&amp;\\u000a\\u001b[31m*x*'))
    assert.ok(!report.split('\n').some((line) => line.startsWith('| `MASS-01`') && line.split(/(?<!\\)\|/).length !== 9))
  })

  test('escaping helpers', () => {
    assert.equal(markdownCode('a_b|c`d'), "`a_b|c'd`")
    assert.equal(markdownCode('a|b', { inTable: true }), '`a∣b`') // U+2223: GFM splits a cell at any pipe a backslash cannot be trusted to escape
    for (const title of ['X\\|Y', 'X\\\\|Y', 'X|Y']) assert.ok(!markdownCode(title, { inTable: true }).includes('|'), title)
    assert.equal(markdownCode(''), '')
    assert.equal(escapeXml('<"\'&>\u0000\ufffe'), '&lt;&quot;&apos;&amp;&gt;\\u0000\\ufffe')
  })

  test('the key is never in the log, the report, the JUnit file or the summary', async () => {
    const summary = join(dir, 'summary.md')
    fake.echoKeyInErrors = true
    fake.unavailable = 10
    const { log, report, junit } = await verify(undefined, { extra: { GITHUB_STEP_SUMMARY: summary } })
    for (const text of [log, report, junit, await readFile(summary, 'utf8')]) {
      assert.match(text, /\\?\*\\?\*\\?\*/) // masked; markdown escapes it as \*\*\*
      assert.ok(!text.includes(API_KEY))
      assert.ok(!text.includes(API_KEY.replace('_', '\\_')))
    }
  })

  test('the key is masked even where markdown escaping would change it', async () => {
    fake.parts.find((p) => p.label === 'Launch').label = 'pasted ' + API_KEY
    const summary = join(dir, 'summary.md')
    const { log, report, junit } = await verify({ checks: [massCheck({ limit: ref('pasted ' + API_KEY, 'max_mass', 'gram', 'kilo') })] }, { extra: { GITHUB_STEP_SUMMARY: summary } })
    for (const text of [log, report, junit, await readFile(summary, 'utf8')]) {
      assert.ok(!text.includes(API_KEY.slice(4)), text)
      assert.ok(!text.includes(API_KEY.replace('_', '\\_')), text)
    }
  })

  test('a key that spells a verdict or an XML name changes neither the verdict nor the structure', async () => {
    fake.variables.get(ids.maxMass).valueStatus = 'stale'
    for (const key of ['ERROR', 'test']) {
      fake.apiKey = key
      const { code, log, report, junit } = await verify({ checks: [massCheck(), powerCheck()] }, { extra: { DALUS_API_KEY: key } })
      assert.equal(code, 2, key)
      assert.equal(verdictOf(log, 'MASS-01'), 'ERROR', key)
      assert.equal(verdictOf(log, 'PWR-02'), 'PASS', key)
      assert.match(report, /⚠️ ERROR/, key)
      assert.equal(junit.match(/<testcase /g).length, 2, key)
      assert.match(junit, /<error message="[^"]*" type="ERROR">/, key)
    }
  })

  test('output paths come from flags, then environment, then defaults, and folders are created', async () => {
    let log = ''
    const report = join(dir, 'a', 'r.md')
    const junit = join(dir, 'b', 'c', 'j.xml')
    const code = await main(['--checks', EXAMPLE], { env: env({ DALUS_REPORT: report, DALUS_JUNIT: junit }), write: (t) => (log += t), now: () => NOW })
    assert.equal(code, 0, log)
    assert.match(await readFile(report, 'utf8'), /PWR-01/)
    assert.match(await readFile(junit, 'utf8'), /PWR-01/)
  })

  test('an output that cannot be written is an error', async () => {
    let log = ''
    const code = await main(['--checks', EXAMPLE, '--report', join(dir), '--junit', join(dir, 'j.xml')], { env: env(), write: (t) => (log += t), now: () => NOW })
    assert.equal(code, 2)
    assert.match(log, /cannot write/)
    assert.match(log, /^wrote JUnit .*j\.xml$/m) // only what was written is listed
  })

  test('an unknown flag is an error', async () => {
    let log = ''
    assert.equal(await main(['--chekcs', 'x'], { env: env(), write: (t) => (log += t) }), 2)
    assert.match(log, /usage/)
  })

  test('the script sets the process exit code', async () => {
    fake.setValue(ids.payloadPower, 30)
    const run = promisify(execFile)
    const script = join(HERE, '..', 'verify.mjs')
    const error = await run(process.execPath, [script, '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { cwd: join(HERE, '..'), env: childEnv() }).then(
      () => null,
      (e) => e,
    )
    assert.equal(error?.code, 1)
    assert.match(error.stdout, /PWR-02 .*FAIL/)
    assert.ok(!error.stdout.includes(API_KEY))
  })

  test('the script writes a job summary only when the test sets one', async () => {
    const run = promisify(execFile)
    const script = join(HERE, '..', 'verify.mjs')
    const summary = join(dir, 'runner-summary.md')
    const saved = process.env.GITHUB_STEP_SUMMARY
    process.env.GITHUB_STEP_SUMMARY = summary // as on this repository's own CI runner
    try {
      await run(process.execPath, [script, '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { cwd: join(HERE, '..'), env: childEnv() })
      await assert.rejects(readFile(summary, 'utf8'), { code: 'ENOENT' })
      const mine = join(dir, 'mine.md')
      await run(process.execPath, [script, '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { cwd: join(HERE, '..'), env: childEnv({ GITHUB_STEP_SUMMARY: mine }) })
      assert.match(await readFile(mine, 'utf8'), /Dalus checks/)
    } finally {
      if (saved === undefined) delete process.env.GITHUB_STEP_SUMMARY
      else process.env.GITHUB_STEP_SUMMARY = saved
    }
  })

  test('npm run check reads the key and model from a .env file, so a run before CI needs no exports', async () => {
    const app = join(dir, 'app')
    for (const f of ['package.json', 'verify.mjs', 'checks.json', 'lib']) await cp(join(HERE, '..', f), join(app, f), { recursive: true })
    await writeFile(join(app, '.env'), `DALUS_API_URL=${fake.url}\nDALUS_API_KEY=${API_KEY}\nDALUS_MODEL=${fake.modelId}\n`)
    const run = promisify(execFile)
    const { stdout } = await run('npm', ['run', '-s', 'check'], { cwd: app, env: { PATH: process.env.PATH } })
    assert.match(stdout, /4 checks: 4 passed, 0 failed, 0 errors/)
    assert.ok(!stdout.includes(API_KEY))
  })

  test('the script runs when started through a symlinked file or folder', async () => {
    const links = await mkdtemp(join(tmpdir(), 'live-checks-links-'))
    try {
      await symlink(join(HERE, '..'), join(links, 'folder'))
      await symlink(join(HERE, '..', 'verify.mjs'), join(links, 'verify.mjs'))
      const run = promisify(execFile)
      for (const script of [join(links, 'folder', 'verify.mjs'), join(links, 'verify.mjs')]) {
        const error = await run(process.execPath, [script, '--checks', EXAMPLE, '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { env: childEnv({ DALUS_API_URL: 'http://127.0.0.1:1' }) }).then(() => null, (e) => e)
        assert.equal(error?.code, 2, script)
        assert.match(error.stdout, /Dalus checks/, script)
      }
    } finally {
      await rm(links, { recursive: true, force: true })
    }
  })
})
