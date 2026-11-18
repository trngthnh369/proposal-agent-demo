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

const fold = (text) => text.normalize('NFC').toLowerCase();
const plain = (text) =>
  fold(text).normalize('NFD').replace(/\p{M}/gu, '').replace(/\u0111/g, 'd');

function variants(term) {
  const out = new Set();
  for (const form of [fold(term), plain(term)]) {
    out.add(form);
    if (/\s/.test(form)) {
      out.add(form.replace(/\s+/g, '-'));
      out.add(form.replace(/\s+/g, ''));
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
  const result = spawnSync('git', ['-C', repo, ...args], { encoding: 'utf8', maxBuffer: GIT_BUFFER });
  if (result.status !== 0) {
    throw new Error(`git ${args[0]} failed (exit ${result.status})`);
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

function scanWorkingTree(repo, matches, report) {
  const files = git(repo, ['ls-files', '-z']).split('\0').filter(Boolean);
  for (const rel of files) {
    if (matches(rel)) report(`${rel}: denylisted term in the file path`);
    const abs = path.join(repo, rel);
    if (!fs.existsSync(abs) || fs.statSync(abs).size > MAX_FILE_BYTES) continue;
    const buffer = fs.readFileSync(abs);
    if (buffer.subarray(0, 8000).includes(0)) continue; // binary
    buffer
      .toString('utf8')
      .split(/\r?\n/)
      .forEach((line, i) => {
        if (matches(line)) report(`${rel}:${i + 1}: denylisted term (not shown)`);
      });
  }
}

function scanHistory(repo, matches, report) {
  const short = (sha) => sha.slice(0, 10);

  const meta = git(repo, ['log', '--all', '--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e']);
  for (const record of meta.split('\x1e')) {
    const [sha, ...fields] = record.trim().split('\x1f');
    if (sha && fields.some(matches)) report(`commit ${short(sha)}: denylisted term in author, committer or message`);
  }

  let current = '';
  const flagged = new Set();
  const patch = git(repo, ['log', '--all', '-p', '--no-color', '--no-ext-diff', '--text', '--format=commit %H']);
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

  for (const ref of git(repo, ['for-each-ref', '--format=%(refname)']).split('\n').filter(Boolean)) {
    if (matches(ref)) report(`ref ${ref}: denylisted term in the ref name`);
  }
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
    const report = (where) => found.push(where);
    scanWorkingTree(repo, matches, report);
    if (withHistory) scanHistory(repo, matches, report);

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
