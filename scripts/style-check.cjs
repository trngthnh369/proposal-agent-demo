#!/usr/bin/env node
// Style gate over every tracked file: em dashes, emoji, hype words and secret-looking strings.
// Reuses the rules of the Claude Code hook (.claude/hooks/style-scan.cjs), so both stay in sync.
// Usage: node scripts/style-check.cjs [repo-dir]   exit 0 clean, 1 findings, 2 error.
'use strict';

const { execFileSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const { scan } = require('../.claude/hooks/style-scan.cjs');

// Files that must name what they look for, and generated lockfiles.
const ALLOWLIST = new Set(['.claude/hooks/style-scan.cjs']);
const SKIP_SUFFIXES = ['package-lock.json', 'uv.lock', '.png', '.jpg', '.gif', '.webp', '.ico', '.pdf'];
const MAX_BYTES = 2 * 1024 * 1024;

function trackedFiles(repo) {
  const out = execFileSync('git', ['-C', repo, 'ls-files', '-z'], { encoding: 'utf8' });
  return out.split('\0').filter(Boolean);
}

function isBinary(buffer) {
  return buffer.subarray(0, 8000).includes(0);
}

function main() {
  const repo = path.resolve(process.argv[2] || '.');
  let files;
  try {
    files = trackedFiles(repo);
  } catch (error) {
    process.stderr.write(`style-check: cannot list files: ${error.message}\n`);
    return 2;
  }

  let total = 0;
  for (const rel of files) {
    if (ALLOWLIST.has(rel) || SKIP_SUFFIXES.some((s) => rel.endsWith(s))) continue;
    const abs = path.join(repo, rel);
    if (!fs.existsSync(abs) || fs.statSync(abs).size > MAX_BYTES) continue;
    const buffer = fs.readFileSync(abs);
    if (isBinary(buffer)) continue;
    const findings = scan(buffer.toString('utf8'));
    for (const finding of findings) {
      process.stdout.write(`${rel}: ${finding}\n`);
    }
    total += findings.length;
  }

  if (total > 0) {
    process.stderr.write(`style-check: ${total} finding(s)\n`);
    return 1;
  }
  process.stdout.write(`style-check: ${files.length} tracked files clean\n`);
  return 0;
}

process.exitCode = main();
