import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

import { escapeMarkdown, escapeXml, main, parseChecks } from '../verify.mjs'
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
    assert.match(report, /503 service\\_unavailable/)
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
    assert.match(report, /^\| PWR-02 \| Sunlit load within the solar array output \| 39 watt \| \\<= \| 36 watt \| ❌ FAIL \| -3 watt \|$/m)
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
    assert.match(junit, /requires value &lt;= limit; value 39 watt, limit 36 watt, margin -3 watt/)
    assert.match(junit, /^<\?xml version="1.0" encoding="UTF-8"\?>/)
    assert.match(junit, /<testsuite name="Dalus checks" tests="4" failures="1" errors="1" skipped="0" timestamp="2026-12-22T10:00:00.000Z">/)
    assert.equal(junit.match(/<testcase /g).length, 4)
    assert.match(junit, /<testcase classname="dalus\.checks" name="PWR-02: Sunlit load within the solar array output"[^>]*>\s*<failure message="39 watt is not &lt;= 36 watt \(margin -3 watt\)"/)
    assert.match(junit, /<testcase classname="dalus\.checks" name="DATA-01: [^"]*"[^>]*>\s*<error message="Dalus could not recalculate daily_data_volume/)
    assert.match(junit, new RegExp(`<property name="revision" value="${fake.revision()}"/>`))
  })

  test('names from the model are escaped in markdown, XML and the log', async () => {
    const evil = 'a|b <script>&\n\u001b[31m*x*'
    fake.parts.find((p) => p.label === 'Launch').label = evil
    fake.variables.get(ids.maxMass).valueStatus = 'stale'
    const { log, report, junit } = await verify({ checks: [massCheck({ title: 'T | <b>', limit: ref(evil, 'max_mass', 'gram', 'kilo') })] })
    assert.ok(!log.includes('\u001b') && !report.includes('\u001b') && !junit.includes('\u001b'))
    assert.ok(report.includes('T \\| \\<b\\>'))
    assert.ok(report.includes('a\\|b \\<script\\>\\&\\\\u000a\\\\u001b\\[31m\\*x\\*'))
    assert.ok(junit.includes('a|b &lt;script&gt;&amp;\\u000a\\u001b[31m*x*'))
    assert.ok(!report.split('\n').some((line) => line.startsWith('| MASS-01') && line.split(/(?<!\\)\|/).length !== 9))
  })

  test('escaping helpers', () => {
    assert.equal(escapeMarkdown('a_b|c`d'), 'a\\_b\\|c\\`d')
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
    const error = await run(process.execPath, [script, '--report', join(dir, 'r.md'), '--junit', join(dir, 'j.xml')], { cwd: join(HERE, '..'), env: { ...process.env, ...env() } }).then(
      () => null,
      (e) => e,
    )
    assert.equal(error?.code, 1)
    assert.match(error.stdout, /PWR-02 .*FAIL/)
    assert.ok(!error.stdout.includes(API_KEY))
  })
})
