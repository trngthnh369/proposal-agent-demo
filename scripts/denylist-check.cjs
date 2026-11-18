#!/usr/bin/env node
// Fails when the repository contains a denylisted term (employer, client or real-person names).
//
// Terms come from the DENYLIST environment variable (one per line; a GitHub Actions secret in
// CI) or, locally, from the gitignored .denylist file. The terms never enter the repo, and this
// script never prints a term or a matching line: only where the match is.
//
// What is scanned:
//   - every tracked file (content and path) in the working tree;
//   - with history (default): every line ever added in any commit, every commit's author,
//     committer and message, every path that ever existed, and every ref name.
// Matching is case-insensitive after Unicode NFC normalisation, and also accent-insensitive
// (Vietnamese diacritics and the letter "d with stroke" are folded), so an accented name also
// matches its unaccented spelling, and a two-word term also matches its hyphenated and joined forms.
//
// Usage: node scripts/denylist-check.cjs [repo-dir] [--no-history]
//   exit 0 clean, 1 match found, 2 cannot check (no terms in CI, shallow clone, tracked
//   .denylist, git error).
'use strict';

const { spawnSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const MIN_TERM_LENGTH = 3; // a tiny pattern would match nearly every line
const MAX_FILE_BYTES = 5 * 1024 * 1024;
const GIT_BUFFER = 512 * 1024 * 1024;

// Whitespace runs (including non-breaking spaces) collapse to one space; format characters
// such as zero-width spaces are removed, so they cannot split a term.
const fold = (text) =>
  text.normalize('NFC').replace(/\p{Cf}/gu, '').replace(/\s+/gu, ' ').toLowerCase();
const plain = (text) =>
  fold(text).normalize('NFD').replace(/\p{M}/gu, '').replace(/\u0111/g, 'd');

function variants(term) {
  const out = new Set();
  for (const form of [fold(term), plain(term)]) {
    out.add(form);
    if (form.includes(' ')) {
      for (const joiner of ['-', '_', '.', '']) out.add(form.replaceAll(' ', joiner));
    }
  }
  return [...out];
}

function makeMatcher(terms) {
  const needles = terms.flatMap(variants);
  return (text) => {
    const folded = fold(text);
    const stripped = plain(text);
    return needles.some((n) => folded.includes(n) || stripped.includes(n));
  };
}

function git(repo, args) {
  // core.quotepath=off: non-ASCII paths appear as UTF-8 text, not octal escapes.
  const result = spawnSync('git', ['-c', 'core.quotepath=off', '-C', repo, ...args], {
    encoding: 'utf8',
    maxBuffer: GIT_BUFFER,
  });
  if (result.status !== 0) {
    const reason = result.error ? result.error.code : `exit ${result.status}`;
    throw new Error(`git ${args[0]} failed (${reason})`);
  }
  return result.stdout;
}

function loadTerms(repo) {
  let raw = process.env.DENYLIST;
  if (!raw) {
    const file = path.join(repo, '.denylist');
    raw = fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '';
  }
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#'));
}

// Output never contains a matched string: a file whose path matches is named by its position
// in `git ls-files`, a ref by its position in `git for-each-ref`, a commit by its short sha.
function scanWorkingTree(repo, matches, report, skipped) {
  const files = git(repo, ['ls-files', '-z']).split('\0').filter(Boolean);
  files.forEach((rel, index) => {
    const pathMatches = matches(rel);
    const label = pathMatches ? `tracked file #${index + 1} (git ls-files order)` : rel;
    if (pathMatches) report(`${label}: denylisted term in the file path`);
    const abs = path.join(repo, rel);
    let stat;
    try {
      stat = fs.lstatSync(abs);
    } catch {
      return; // deleted in the working tree
    }
    if (!stat.isFile() || stat.size > MAX_FILE_BYTES) {
      skipped.push(label);
      return;
    }
    const buffer = fs.readFileSync(abs);
    if (buffer.subarray(0, 8000).includes(0)) {
      skipped.push(label); // binary
      return;
    }
    buffer
      .toString('utf8')
      .split(/\r?\n/)
      .forEach((line, i) => {
        if (matches(line)) report(`${label}:${i + 1}: denylisted term (not shown)`);
      });
  });
}

function scanHistory(repo, matches, report) {
  const short = (sha) => sha.slice(0, 10);

  const meta = git(repo, ['log', '--all', '--format=%x1e%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B']);
  for (const record of meta.split('\x1e')) {
    if (!record.trim()) continue;
    const sha = record.trim().split('\x1f', 1)[0];
    if (matches(record)) report(`commit ${short(sha)}: denylisted term in author, committer or message`);
  }

  let current = '';
  const flagged = new Set();
  // -m: merge commits get a diff per parent, so content added in a merge resolution is scanned.
  const patch = git(repo, [
    'log', '--all', '-m', '-p', '--no-color', '--no-ext-diff', '--text', '--format=commit %H',
  ]);
  for (const line of patch.split('\n')) {
    if (line.startsWith('commit ')) {
      current = line.slice(7).trim();
    } else if ((line.startsWith('+') || line.startsWith('diff --git ')) && matches(line)) {
      if (!flagged.has(current)) {
        flagged.add(current);
        report(`commit ${short(current)}: denylisted term in committed content or a path`);
      }
    }
  }

  const refs = git(repo, [
    'for-each-ref', '--format=%(refname)%1f%(taggername)%1f%(taggeremail)%1f%(contents)%1e',
  ]);
  refs.split('\x1e').filter((r) => r.trim()).forEach((record, index) => {
    if (matches(record)) report(`ref #${index + 1} (git for-each-ref order): denylisted term in its name or tag`);
  });
}

function main() {
  const args = process.argv.slice(2);
  const repo = path.resolve(args.find((a) => !a.startsWith('--')) || '.');
  const withHistory = !args.includes('--no-history');

  const terms = loadTerms(repo);
  if (terms.length === 0) {
    if (process.env.CI) {
      process.stderr.write('denylist-check: FAILED CLOSED, the DENYLIST secret is missing or empty\n');
      return 2;
    }
    process.stderr.write('denylist-check: skipped, no DENYLIST variable and no .denylist file\n');
    return 0;
  }
  if (terms.some((t) => t.length < MIN_TERM_LENGTH)) {
    process.stderr.write(`denylist-check: every term needs at least ${MIN_TERM_LENGTH} characters\n`);
    return 2;
  }

  try {
    if (git(repo, ['ls-files', '--', '.denylist']).trim()) {
      process.stderr.write('denylist-check: .denylist is tracked by git; remove it from the index\n');
      return 2;
    }
    if (withHistory && git(repo, ['rev-parse', '--is-shallow-repository']).trim() === 'true') {
      process.stderr.write('denylist-check: shallow clone, history is incomplete (use fetch-depth: 0)\n');
      return 2;
    }

    const matches = makeMatcher(terms);
    const found = [];
    const skipped = [];
    const report = (where) => found.push(where);
    scanWorkingTree(repo, matches, report, skipped);
    if (withHistory) scanHistory(repo, matches, report);

    if (skipped.length > 0) {
      process.stderr.write(
        `denylist-check: ${skipped.length} tracked file(s) not scanned (binary, link or over 5 MB)\n`,
      );
    }
    if (found.length === 0) {
      const scope = withHistory ? 'tracked files and history' : 'tracked files';
      process.stdout.write(`denylist-check: ${terms.length} term(s), no match in ${scope}\n`);
      return 0;
    }
    for (const where of found) process.stdout.write(`${where}\n`);
    process.stderr.write(`denylist-check: ${found.length} match(es)\n`);
    return 1;
  } catch (error) {
    process.stderr.write(`denylist-check: ${error.message}\n`);
    return 2;
  }
}

process.exitCode = main();
