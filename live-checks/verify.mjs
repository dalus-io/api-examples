#!/usr/bin/env node
// Run the engineering checks in checks.json against the live values of a Dalus model.
//
// Reads the branch once (one revision), evaluates every check as PASS, FAIL or ERROR, and shows the
// result three ways: a table in the log, report.md (also appended to GITHUB_STEP_SUMMARY when set),
// and a JUnit XML file for CI test reports. Exit 0 when all pass, 1 when any fails, 2 on any error.
//
//   node verify.mjs [--checks checks.json] [--report report.md] [--junit test-results/dalus-checks.xml]
//
// Environment: DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL, optional DALUS_BRANCH, and optionally
// DALUS_CHECKS, DALUS_REPORT, DALUS_JUNIT for the paths.

import { appendFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'
import { parseArgs } from 'node:util'

import { Dalus, DalusError, clean, isMainModule, mask, quantity, showNumber } from './lib/dalus.mjs'

export const EXIT_PASS = 0
export const EXIT_FAIL = 1
export const EXIT_ERROR = 2
const OPS = ['<=', '<', '>=', '>', '==']
const RELATIVE_TOLERANCE = 1e-12 // 3.6000000000000005 kg is 3.6 kg; far below any real difference
const MARGIN_DIGITS = 6
const CHECK_KEYS = ['id', 'title', 'value', 'op', 'limit', 'tolerance']
const REF_KEYS = ['part', 'name', 'id', 'unit', 'prefix']
const NUMBER_KEYS = ['number', 'unit', 'prefix']
const VERDICT_MARK = { PASS: '✅ PASS', FAIL: '❌ FAIL', ERROR: '⚠️ ERROR' }
const USAGE = 'usage: node verify.mjs [--checks checks.json] [--report report.md] [--junit test-results/dalus-checks.xml]'

// ---- the checks file ---------------------------------------------------------------------

class Problem extends Error {}

const json = (value) => JSON.stringify(value)
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)

function onlyKeys(object, allowed, where) {
  for (const key of Object.keys(object)) if (!allowed.includes(key)) throw new Problem(`${where}: unknown field ${json(key)}; allowed: ${allowed.join(', ')}`)
}

function unitOf(object, where) {
  if (!('unit' in object)) throw new Problem(`${where}: state the unit as Dalus names it ("unit": "watt"), or "unit": null for none`)
  if (object.unit !== null && (typeof object.unit !== 'string' || !object.unit)) throw new Problem(`${where}: unit must be text or null`)
  const prefix = object.prefix ?? null
  if (prefix !== null && (typeof prefix !== 'string' || !prefix)) throw new Problem(`${where}: prefix must be text or null`)
  return { unit: object.unit, prefix }
}

function parseRef(ref, where) {
  if (!isObject(ref)) throw new Problem(`${where} must be an object such as {"part": "Payload", "name": "power", "unit": "watt"}`)
  onlyKeys(ref, REF_KEYS, where)
  if (('name' in ref) === ('id' in ref)) throw new Problem(`${where}: give a variable name or an id, not both`)
  for (const key of ['name', 'id', 'part']) {
    if (key in ref && (typeof ref[key] !== 'string' || !ref[key])) throw new Problem(`${where}: ${key} must be non-empty text`)
  }
  return { part: ref.part, name: ref.name, id: ref.id, ...unitOf(ref, where) }
}

function parseLimit(limit) {
  if (typeof limit === 'number') throw new Problem(`limit: state its unit: {"number": ${limit}, "unit": "...", "prefix": "..."}`)
  if (isObject(limit) && 'number' in limit) {
    onlyKeys(limit, NUMBER_KEYS, 'limit')
    if (typeof limit.number !== 'number' || !Number.isFinite(limit.number)) throw new Problem('limit: number must be a number')
    return { number: limit.number, ...unitOf(limit, 'limit') }
  }
  return parseRef(limit, 'limit')
}

function parseCheck(raw, index, seen) {
  const label = isObject(raw) && typeof raw.id === 'string' && raw.id ? raw.id : `#${index + 1}`
  const check = { id: label, title: isObject(raw) && typeof raw.title === 'string' ? raw.title : '' }
  try {
    if (!isObject(raw)) throw new Problem('each check must be an object')
    onlyKeys(raw, CHECK_KEYS, 'check')
    if (typeof raw.id !== 'string' || !raw.id) throw new Problem('id must be non-empty text')
    if (seen.has(raw.id)) throw new Problem(`id ${json(raw.id)} is used more than once`)
    seen.add(raw.id)
    if (typeof raw.title !== 'string' || !raw.title) throw new Problem('title must be non-empty text')
    if (!OPS.includes(raw.op)) throw new Problem(`op must be one of ${OPS.join(' ')}`)
    check.op = raw.op
    if (isObject(raw.value) && 'sum' in raw.value) {
      onlyKeys(raw.value, ['sum'], 'value')
      if (!Array.isArray(raw.value.sum) || !raw.value.sum.length) throw new Problem('value: sum must be a list of one or more parameters')
      check.sum = raw.value.sum.map((ref, i) => parseRef(ref, `value.sum[${i}]`))
    } else {
      check.sum = [parseRef(raw.value, 'value')]
    }
    check.limit = parseLimit(raw.limit)
    if ('tolerance' in raw) {
      if (raw.op !== '==') throw new Problem('tolerance only with ==')
      if (typeof raw.tolerance !== 'number' || !Number.isFinite(raw.tolerance) || raw.tolerance < 0) throw new Problem('tolerance must be a number of 0 or more')
    }
    check.tolerance = raw.tolerance ?? 0
    const unit = (side) => [side.prefix, side.unit].filter(Boolean).join(' ') || 'no unit'
    for (const side of check.sum) {
      if (side.unit !== check.limit.unit || side.prefix !== check.limit.prefix) {
        throw new Problem(`the value is in ${unit(side)} and the limit in ${unit(check.limit)}; state both sides in the same unit and prefix (no unit conversion)`)
      }
    }
    check.unit = check.limit.unit
    check.prefix = check.limit.prefix
  } catch (error) {
    if (!(error instanceof Problem)) throw error
    check.problem = error.message
  }
  return check
}

/** The first key given twice in one object of valid JSON text, or undefined. JSON.parse keeps only the
 * last, so {"number": 20, "number": 40} would silently check 40. */
function duplicateKey(text) {
  const stack = [] // per open object: the keys seen and whether the next string is a key; null for an array
  for (let i = 0; i < text.length; i += 1) {
    const c = text[i]
    if (c === '{') stack.push({ keys: new Set(), expectKey: true })
    else if (c === '[') stack.push(null)
    else if (c === '}' || c === ']') stack.pop()
    else if (c === ',' && stack.at(-1)) stack.at(-1).expectKey = true
    else if (c === '"') {
      let end = i + 1
      while (text[end] !== '"') end += text[end] === '\\' ? 2 : 1
      const top = stack.at(-1)
      if (top?.expectKey) {
        const key = JSON.parse(text.slice(i, end + 1)) // decoded, so "\u0063hecks" is "checks"
        if (top.keys.has(key)) return key
        top.keys.add(key)
        top.expectKey = false
      }
      i = end
    }
  }
  return undefined
}

/** The checks, each with `problem` when it is not valid; or `problem` for the whole file. */
export function parseChecks(text) {
  let file
  try {
    file = JSON.parse(text)
  } catch (error) {
    return { problem: `not JSON: ${error.message}`, checks: [] }
  }
  const twice = duplicateKey(text)
  if (twice !== undefined) return { problem: `key ${json(twice)} given twice in one object; JSON keeps only the last, so the file is refused`, checks: [] }
  if (!isObject(file) || !Array.isArray(file.checks)) return { problem: 'the file must be an object with a "checks" list', checks: [] }
  const extra = Object.keys(file).find((key) => key !== 'checks')
  if (extra !== undefined) return { problem: `unknown field ${json(extra)} at the top; only "checks"`, checks: [] }
  if (!file.checks.length) return { problem: 'no checks: a run that checks nothing would pass', checks: [] }
  const seen = new Set()
  return { checks: file.checks.map((raw, i) => parseCheck(raw, i, seen)) }
}

// ---- evaluation --------------------------------------------------------------------------

function readNumber(snapshot, ref) {
  const found = snapshot.parameter({ name: ref.name, id: ref.id, part: ref.part, unit: ref.unit, prefix: ref.prefix })
  if (typeof found.value !== 'number' || !Number.isFinite(found.value)) {
    throw new DalusError(`${found.name} in ${found.part ?? 'the model'} is ${found.quantity} in Dalus, not a finite number.`)
  }
  if (found.status === 'nonFinite') throw new DalusError(`${found.name} in ${found.part ?? 'the model'} is ${found.quantity} but Dalus marks it nonFinite; not using it.`)
  return found
}

/** The sum with Neumaier's compensation, so the order of the terms rarely matters: 1e16 + 1 + 1 + 10000
 * is 10000000000010002 either way. It is not exactly rounded, so a result within the one-part-in-10^12
 * noise allowance can still depend on the order; anything that far from the limit is a tie, not a margin. */
function compensatedSum(values) {
  let sum = 0
  let lost = 0
  for (const x of values) {
    const next = sum + x
    lost += Math.abs(sum) >= Math.abs(x) ? sum - next + x : x - next + sum
    sum = next
  }
  return sum + lost
}

/** PASS, FAIL or ERROR for one valid check against one snapshot. */
function evaluate(check, snapshot) {
  const op = check.op === '==' && check.tolerance ? `== ±${showNumber(check.tolerance)}` : check.op
  const row = { id: check.id, title: check.title, op, inputs: [] }
  const show = (number) => quantity(number, check.prefix, check.unit)
  try {
    const terms = check.sum.map((ref) => readNumber(snapshot, ref))
    row.inputs.push(...terms)
    const twice = terms.find((p, i) => terms.findIndex((q) => q.id === p.id) !== i)
    if (twice) throw new DalusError(`The sum counts ${twice.name} (id ${twice.id}) twice: two of its entries name the same variable in Dalus.`)
    const value = compensatedSum(terms.map((p) => p.value))
    if (!Number.isFinite(value)) throw new DalusError('The sum is too large to be a finite number.')
    row.value = show(value)
    let limit = check.limit.number
    if (limit === undefined) {
      const found = readNumber(snapshot, check.limit)
      row.inputs.push(found)
      limit = found.value
    }
    row.limit = show(limit)
    // Float noise scales with the numbers that produced a result, not with the result: 0.1 + 0.2 - 0.3 is
    // 5.6e-17, and 18.1 - 18 is 0.1000000000000014. Anything within the allowance counts as exactly 0.
    const magnitude = Math.max(Math.abs(limit), compensatedSum(terms.map((p) => Math.abs(p.value))), check.op === '==' ? check.tolerance : 0)
    if (![value, limit, magnitude].every(Number.isFinite)) throw new DalusError('The numbers are too large to compare safely: their sizes add up past the largest number.')
    const noise = RELATIVE_TOLERANCE * magnitude
    let difference = value - limit
    if (Math.abs(difference) <= noise) difference = 0
    let margin = { '<=': -difference, '<': -difference, '>=': difference, '>': difference, '==': check.tolerance - Math.abs(difference) }[check.op]
    if (Math.abs(margin) <= noise) margin = 0
    if (!Number.isFinite(margin)) throw new DalusError('The margin is too large to be a finite number.')
    const pass = check.op === '<' || check.op === '>' ? margin > 0 : margin >= 0
    row.margin = show(margin === 0 ? 0 : Number(margin.toPrecision(MARGIN_DIGITS)))
    row.verdict = pass ? 'PASS' : 'FAIL'
    if (!pass) row.message = `${row.value} is not ${op} ${row.limit} (margin ${row.margin})`
  } catch (error) {
    if (!(error instanceof DalusError)) throw error
    Object.assign(row, { verdict: 'ERROR', message: error.message })
  }
  return row
}

// ---- output ------------------------------------------------------------------------------

/**
 * Text from the model or the checks file as a Markdown code span: nothing in a code span is a link,
 * emphasis or HTML in any CommonMark or GFM renderer. Backticks become ', and in a table cell | becomes
 * ∣ (U+2223): GFM splits a row at a pipe before it reads code spans, and \\| is not safe after a backslash.
 */
export function markdownCode(text, { inTable = false } = {}) {
  const inner = clean(text ?? '').replaceAll('`', "'")
  if (!inner) return ''
  return '`' + (inTable ? inner.replaceAll('|', '∣') : inner) + '`'
}

/** XML text and attribute values; characters XML 1.0 cannot hold are written as \uXXXX. */
export function escapeXml(text) {
  return clean(text)
    .replace(/[\ufffe\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16))
    .replace(/[<>&"']/g, (c) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;', "'": '&apos;' })[c])
}

const inputLine = (p) => `${p.part ?? '(no part)'} / ${p.name} = ${p.quantity}`
const count = (rows, verdict) => rows.filter((r) => r.verdict === verdict).length

function totals(result) {
  if (result.fileProblem) return 'checks file error, nothing was checked (1 error)' // as in the JUnit file
  const rows = result.rows
  const errors = count(rows, 'ERROR')
  return `${rows.length} checks: ${count(rows, 'PASS')} passed, ${count(rows, 'FAIL')} failed, ${errors} error${errors === 1 ? '' : 's'}`
}

function source(result) {
  return [`model ${result.model ?? '(not set)'}`, `branch ${result.branch}`, `revision ${result.revision ?? '(not read)'}`]
}

function logText(result) {
  const lines = [`Dalus checks: ${source(result).map(clean).join(', ')}`, `${result.rows.length} checks from ${clean(result.checksPath)}`, '']
  if (result.readError) lines.push(`ERROR could not read Dalus: ${clean(result.readError)}`, '')
  if (result.fileProblem) lines.push(`ERROR ${clean(result.checksPath)}: ${clean(result.fileProblem)}`, '')
  const table = [['CHECK', 'TITLE', 'VALUE', 'OP', 'LIMIT', 'VERDICT', 'MARGIN'], ...result.rows.map((r) => [r.id, r.title, r.value, r.op, r.limit, r.verdict, r.margin].map((x) => clean(x ?? '')))]
  const widths = table[0].map((_, i) => Math.max(...table.map((row) => row[i].length)))
  if (result.rows.length) for (const row of table) lines.push(row.map((cell, i) => cell.padEnd(widths[i])).join('  ').trimEnd())
  const details = result.rows.flatMap((r) => [
    ...(r.message ? [`${r.verdict} ${clean(r.id)}: ${clean(r.message)}`] : []),
    ...r.inputs.map((p) => `  ${clean(r.id)}  ${clean(inputLine(p))}`),
  ])
  if (details.length) lines.push('', ...details)
  lines.push('', totals(result))
  return lines.join('\n') + '\n'
}

export function markdown(result) {
  const failed = count(result.rows, 'ERROR') || result.readError || result.fileProblem ? '⚠️' : count(result.rows, 'FAIL') ? '❌' : '✅'
  const code = (text) => markdownCode(text)
  const cell = (text) => markdownCode(text, { inTable: true })
  const lines = [
    `### ${failed} Dalus checks: ${totals(result)}`,
    '',
    `model ${code(result.model ?? '(not set)')}, branch ${code(result.branch)}, revision ${code(result.revision ?? '(not read)')}, read ${result.time}`,
    '',
  ]
  if (result.readError) lines.push(`**Could not read Dalus:** ${code(result.readError)}`, '')
  if (result.fileProblem) lines.push(`**Checks file** ${code(result.checksPath)}: ${code(result.fileProblem)}`, '')
  if (result.rows.length) {
    lines.push('| Check | Title | Value | Op | Limit | Verdict | Margin |', '|---|---|---|---|---|---|---|')
    for (const r of result.rows) {
      lines.push(`| ${[r.id, r.title, r.value, r.op, r.limit].map(cell).join(' | ')} | ${VERDICT_MARK[r.verdict]} | ${cell(r.margin)} |`)
    }
    const notes = result.rows.filter((r) => r.message).map((r) => `- ${code(r.id)} ${r.verdict}: ${code(r.message)}`)
    if (notes.length) lines.push('', ...notes)
    const inputs = result.rows.flatMap((r) => r.inputs.map((p) => `- ${code(r.id)}: ${code(inputLine(p))}`))
    if (inputs.length) lines.push('', '<details><summary>Values read from Dalus</summary>', '', ...inputs, '', '</details>')
  }
  return lines.join('\n') + '\n\n'
}

export function junit(result) {
  const rows = result.rows.length ? result.rows : [{ id: 'checks file', title: '', verdict: 'ERROR', message: result.fileProblem, inputs: [] }]
  const attrs = (object) => Object.entries(object).map(([k, v]) => ` ${k}="${escapeXml(v)}"`).join('')
  const counts = { tests: rows.length, failures: count(rows, 'FAIL'), errors: count(rows, 'ERROR') }
  const lines = ['<?xml version="1.0" encoding="UTF-8"?>', `<testsuites${attrs({ name: 'Dalus checks', ...counts })}>`]
  lines.push(`  <testsuite${attrs({ name: 'Dalus checks', ...counts, skipped: 0, timestamp: result.time })}>`, '    <properties>')
  for (const [name, value] of Object.entries({ model: result.model ?? '', branch: result.branch, revision: result.revision ?? '' })) lines.push(`      <property${attrs({ name, value })}/>`)
  lines.push('    </properties>')
  const names = new Set()
  for (const [i, r] of rows.entries()) {
    // Unique by construction: CI test reports merge testcases of one name, so append (#n) until unused.
    const base = r.title ? `${r.id}: ${r.title}` : r.id
    let name = base
    for (let n = i + 1; names.has(escapeXml(name)); n += 1) name = `${base} (#${n})` // compared as written
    names.add(escapeXml(name))
    const compared = r.margin === undefined ? null : `requires value ${r.op} limit; value ${r.value}, limit ${r.limit}, margin ${r.margin}`
    const body = [r.message, compared, ...r.inputs.map(inputLine)].filter(Boolean).map(escapeXml).join('\n') // the reason first
    if (r.verdict === 'PASS') {
      lines.push(`    <testcase${attrs({ classname: 'dalus.checks', name, time: 0 })}>`, `      <system-out>${body}</system-out>`, '    </testcase>')
    } else {
      const element = r.verdict === 'FAIL' ? 'failure' : 'error'
      lines.push(`    <testcase${attrs({ classname: 'dalus.checks', name, time: 0 })}>`, `      <${element}${attrs({ message: r.message, type: r.verdict })}>${body}</${element}>`, '    </testcase>')
    }
  }
  lines.push('  </testsuite>', '</testsuites>')
  return lines.join('\n') + '\n'
}

// ---- main --------------------------------------------------------------------------------

export async function main(argv = process.argv.slice(2), { env = process.env, write = (text) => process.stdout.write(text), now = () => new Date(), sleep } = {}) {
  const secret = env.DALUS_API_KEY
  const out = write // every free text is masked below, never the verdicts or the structure around them
  const text = (x) => clean(mask(x, secret))
  let options
  try {
    options = parseArgs({ args: argv, options: { checks: { type: 'string' }, report: { type: 'string' }, junit: { type: 'string' } } }).values
  } catch (error) {
    out(`error: ${text(error.message)}\n${USAGE}\n`)
    return EXIT_ERROR
  }
  const paths = {
    checks: options.checks ?? (env.DALUS_CHECKS || 'checks.json'),
    report: options.report ?? (env.DALUS_REPORT || 'report.md'),
    junit: options.junit ?? (env.DALUS_JUNIT || 'test-results/dalus-checks.xml'),
  }
  const result = { model: env.DALUS_MODEL || null, branch: env.DALUS_BRANCH || 'main', revision: null, time: now().toISOString(), checksPath: paths.checks, rows: [] }

  let parsed
  try {
    const bytes = await readFile(paths.checks)
    let text
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
    } catch {
      text = null
    }
    parsed = text === null ? { problem: 'the checks file is not valid UTF-8', checks: [] } : parseChecks(text)
  } catch (error) {
    parsed = { problem: `cannot read the checks file: ${error.message}`, checks: [] }
  }
  if (parsed.problem) {
    result.fileProblem = parsed.problem
  } else {
    const valid = parsed.checks.filter((c) => !c.problem)
    let snapshot
    if (valid.length) {
      try {
        snapshot = await Dalus.fromEnv(env, { sleep }).snapshot()
        Object.assign(result, { revision: snapshot.revision, branch: snapshot.branch })
      } catch (error) {
        if (!(error instanceof DalusError)) throw error
        result.readError = error.message
      }
    }
    result.rows = parsed.checks.map((check) => {
      if (check.problem) return { id: check.id, title: check.title, verdict: 'ERROR', message: `${paths.checks}: ${check.problem}`, inputs: [] }
      if (!snapshot) return { id: check.id, title: check.title, op: check.op, verdict: 'ERROR', message: `could not read Dalus: ${result.readError}`, inputs: [] }
      return evaluate(check, snapshot)
    })
  }

  let code = result.fileProblem || result.readError || count(result.rows, 'ERROR') ? EXIT_ERROR : count(result.rows, 'FAIL') ? EXIT_FAIL : EXIT_PASS
  // Mask the key in the free text only, and before any escaping, which could change how it is spelled
  // (dal_ → dal\\_). Verdicts, operators and the output's own structure are never masked: a key that
  // happens to spell ERROR or test must not change a verdict or break the XML.
  const free = (x) => (typeof x === 'string' ? mask(x, secret) : x)
  for (const key of ['model', 'branch', 'revision', 'checksPath', 'readError', 'fileProblem']) result[key] = free(result[key])
  result.rows = result.rows.map((r) => ({
    ...r,
    ...Object.fromEntries(['id', 'title', 'value', 'limit', 'margin', 'message'].map((key) => [key, free(r[key])])),
    inputs: r.inputs.map((p) => ({ part: free(p.part), name: free(p.name), quantity: free(p.quantity) })),
  }))
  out(logText(result))
  const report = markdown(result)
  const outputs = [
    [paths.report, () => writeFile(paths.report, report), 'report'],
    [paths.junit, () => writeFile(paths.junit, junit(result)), 'JUnit'],
    ...(env.GITHUB_STEP_SUMMARY ? [[env.GITHUB_STEP_SUMMARY, () => appendFile(env.GITHUB_STEP_SUMMARY, report), 'job summary']] : []),
  ]
  const written = []
  for (const [path, save, name] of outputs) {
    try {
      await mkdir(dirname(path), { recursive: true })
      await save()
      written.push(`${name} ${text(path)}`)
    } catch (error) {
      out(`error: cannot write ${text(path)}: ${text(error.message)}\n`)
      code = EXIT_ERROR
    }
  }
  out(written.length ? `wrote ${written.join(', ')}\n` : 'wrote nothing\n')
  return code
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
