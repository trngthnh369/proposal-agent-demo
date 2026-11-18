// Seeded-input tests for the CI checks: each must fail on bad input and pass on clean input.
// Bad content is built at runtime, so this file itself stays clean.
'use strict';

const assert = require('node:assert/strict');
const { spawnSync, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');

const ROOT = path.resolve(__dirname, '..', '..');
const c = String.fromCodePoint;
const EMPTY_HOOKS = fs.mkdtempSync(path.join(os.tmpdir(), 'no-hooks-'));

// Synthetic denylist terms, built at runtime.
const ASCII_TERM = ['Example', 'Widgets', 'Ltd'].join(' ');
// "Tran Van Example" with Vietnamese diacritics, in NFC.
const VI_TERM = `Tr${c(0x1ea7)}n V${c(0x103)}n Example`;

function gitIn(repo, ...args) {
  // An empty hooks dir: machine-wide commit hooks must not run on synthetic test repos.
  execFileSync('git', ['-C', repo, '-c', `core.hooksPath=${EMPTY_HOOKS}`, ...args], { stdio: 'pipe' });
}

function tempRepo(files, { commit = false } = {}) {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'checks-'));
  execFileSync('git', ['init', '-q', repo]);
  gitIn(repo, 'config', 'user.name', 'Synthetic Tester');
  gitIn(repo, 'config', 'user.email', 'tester@example.invalid');
  writeAndStage(repo, files);
  if (commit) gitIn(repo, 'commit', '-q', '-m', 'initial');
  return repo;
}

function writeAndStage(repo, files) {
  for (const [rel, content] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(repo, rel)), { recursive: true });
    fs.writeFileSync(path.join(repo, rel), content);
  }
  gitIn(repo, 'add', '-A');
}

function run(script, repo, env = {}, extraArgs = []) {
  const clean = { ...process.env };
  delete clean.DENYLIST;
  delete clean.CI;
  return spawnSync(process.execPath, [path.join(ROOT, 'scripts', script), repo, ...extraArgs], {
    encoding: 'utf8',
    env: { ...clean, ...env },
  });
}

function assertNoTermLeak(result, term) {
  const output = (result.stdout + result.stderr).toLowerCase();
  assert.ok(!output.includes(term.toLowerCase()), 'output must not contain the term');
}

test('style-check fails on an em dash, an emoji and a hype word', () => {
  const repo = tempRepo({
    'a.md': `one ${c(0x2014)} two\n`,
    'b.md': `done ${c(0x1f680)}\n`,
    'c.md': `a ${['revolution', 'ary'].join('')} tool\n`,
  });
  const result = run('style-check.cjs', repo);
  assert.equal(result.status, 1);
  assert.match(result.stdout, /a\.md: line 1: em dash/);
  assert.match(result.stdout, /b\.md: line 1: emoji/);
  assert.match(result.stdout, /c\.md: line 1: hype word/);
});

test('style-check passes on clean files', () => {
  const repo = tempRepo({ 'a.md': 'Plain words - and a plain hyphen.\n' });
  assert.equal(run('style-check.cjs', repo).status, 0);
});

test('style-check passes on this repository', () => {
  const result = run('style-check.cjs', ROOT);
  assert.equal(result.status, 0, result.stdout + result.stderr);
});

test('denylist-check reports file and line but never the term', () => {
  const repo = tempRepo({ 'notes.md': `ok\nprepared for ${ASCII_TERM.toUpperCase()}\n` });
  const result = run('denylist-check.cjs', repo, { DENYLIST: `# comment\n${ASCII_TERM}\n` });
  assert.equal(result.status, 1);
  assert.match(result.stdout, /^notes\.md:2: denylisted term \(not shown\)$/m);
  assertNoTermLeak(result, ASCII_TERM);
});

test('denylist-check matches accented terms in NFD, unaccented and hyphenated forms', () => {
  const nfd = VI_TERM.normalize('NFD');
  const unaccented = 'tran van example';
  const hyphenated = 'tran-van-example';
  for (const content of [nfd, unaccented.toUpperCase(), `https://${hyphenated}.invalid`]) {
    const repo = tempRepo({ 'a.md': `${content}\n` });
    const result = run('denylist-check.cjs', repo, { DENYLIST: VI_TERM }, ['--no-history']);
    assert.equal(result.status, 1, `missed: ${JSON.stringify(content)}`);
    assertNoTermLeak(result, VI_TERM);
  }
});

test('denylist-check finds a term that only survives in history', () => {
  const repo = tempRepo({ 'a.md': `${ASCII_TERM}\n` }, { commit: true });
  writeAndStage(repo, { 'a.md': 'clean now\n' });
  gitIn(repo, 'commit', '-q', '-m', 'remove it');
  const result = run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM });
  assert.equal(result.status, 1);
  assert.match(result.stdout, /^commit [0-9a-f]{10}: denylisted term in committed content/m);
  assert.equal(run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM }, ['--no-history']).status, 0);
});

test('denylist-check finds a term in a commit message and in a file path', () => {
  const repo = tempRepo({ 'clean.md': 'x\n' });
  gitIn(repo, 'commit', '-q', '-m', `notes for ${ASCII_TERM}`);
  writeAndStage(repo, { [`docs/${ASCII_TERM.replace(/ /g, '-')}.md`]: 'x\n' });
  const result = run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM });
  assert.equal(result.status, 1);
  assert.match(result.stdout, /in author, committer or message/);
  assert.match(result.stdout, /in the file path/);
  assertNoTermLeak(result, ASCII_TERM);
});

test('denylist-check never prints a matching path or ref name', () => {
  const slug = ASCII_TERM.replace(/ /g, '-');
  const repo = tempRepo({ [`docs/${slug}.md`]: 'x\n' }, { commit: true });
  gitIn(repo, 'branch', `feature/${slug}`);
  const result = run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM });
  assert.equal(result.status, 1);
  assert.match(result.stdout, /tracked file #1 \(git ls-files order\): denylisted term in the file path/);
  assert.match(result.stdout, /ref #\d+ \(git for-each-ref order\)/);
  assertNoTermLeak(result, slug);
  assertNoTermLeak(result, ASCII_TERM);
});

test('denylist-check sees through spacing tricks and joined forms', () => {
  const [a, b, d] = ASCII_TERM.split(' ');
  const tricks = [
    `${a}  ${b}\t${d}`, // repeated whitespace
    `${a}${c(0xa0)}${b} ${d}`, // non-breaking space
    `${a}${c(0x200b)} ${b} ${d}`, // zero-width space
    `${a}_${b}_${d}`,
    `${a}.${b}.${d}@mail.invalid`,
  ];
  for (const content of tricks) {
    const repo = tempRepo({ 'a.md': `${content}\n` });
    const result = run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM }, ['--no-history']);
    assert.equal(result.status, 1, `missed: ${JSON.stringify(content)}`);
  }
});

test('denylist-check passes when no term matches', () => {
  const repo = tempRepo({ 'notes.md': 'synthetic content only\n' }, { commit: true });
  assert.equal(run('denylist-check.cjs', repo, { DENYLIST: ASCII_TERM }).status, 0);
});

test('denylist-check refuses a tracked .denylist file', () => {
  const repo = tempRepo({ '.denylist': `${ASCII_TERM}\n` });
  const result = run('denylist-check.cjs', repo);
  assert.equal(result.status, 2);
  assert.match(result.stderr, /\.denylist is tracked/);
});

test('denylist-check fails closed in CI without terms', () => {
  const repo = tempRepo({ 'notes.md': 'x\n' });
  const result = run('denylist-check.cjs', repo, { CI: 'true' });
  assert.equal(result.status, 2);
  assert.match(result.stderr, /FAILED CLOSED/);
});

test('denylist-check refuses a shallow clone when scanning history', () => {
  const origin = tempRepo({ 'a.md': 'one\n' }, { commit: true });
  writeAndStage(origin, { 'a.md': 'two\n' });
  gitIn(origin, 'commit', '-q', '-m', 'second');
  const shallow = fs.mkdtempSync(path.join(os.tmpdir(), 'shallow-'));
  execFileSync('git', ['clone', '-q', '--depth', '1', `file://${origin}`, shallow], { stdio: 'pipe' });
  const result = run('denylist-check.cjs', shallow, { DENYLIST: ASCII_TERM });
  assert.equal(result.status, 2);
  assert.match(result.stderr, /shallow clone/);
});

test('denylist-check skips locally without terms', () => {
  const repo = tempRepo({ 'notes.md': 'x\n' });
  assert.equal(run('denylist-check.cjs', repo).status, 0);
});

test('denylist-check rejects terms too short to be safe', () => {
  const repo = tempRepo({ 'notes.md': 'x\n' });
  assert.equal(run('denylist-check.cjs', repo, { DENYLIST: 'ab' }).status, 2);
});
