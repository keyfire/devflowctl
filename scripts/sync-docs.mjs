// Keeps the site pages under docs/ and the root READMEs / CHANGELOGs in sync.
//
// Down: CHANGELOG.md and CHANGELOG.ru.md are mirrored into docs/changelog*.md.
// Up: sections shared between docs/*.md and README*.md are injected between marker comments.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const PAGES = [
  {
    from: 'CHANGELOG.md',
    to: 'docs/changelog.md',
    note: (from) => `Assembled from ${from}; rebuilt by python scripts/rebuild-docs.py. Do not edit by hand.`,
    front: {
      title: 'Changelog',
      description: 'What changed in devflowctl from release to release, grouped by day.',
      label: 'Changelog',
      order: 8,
    },
  },
  {
    from: 'CHANGELOG.ru.md',
    to: 'docs/changelog.ru.md',
    note: (from) => `Собрано из ${from}; пересборка – python scripts/rebuild-docs.py. Не редактировать вручную.`,
    front: {
      title: 'История изменений',
      description: 'Что менялось в devflowctl от версии к версии, с разбивкой по дням.',
      label: 'История изменений',
      order: 8,
    },
  },
];

const INJECTIONS = [
  { from: 'docs/index.md', section: 'Features', into: 'README.md', marker: 'features' },
  { from: 'docs/index.md', section: 'Installation', into: 'README.md', marker: 'installation' },
  { from: 'docs/index.md', section: 'Quick start', into: 'README.md', marker: 'quickstart' },
  { from: 'docs/index.md', section: 'Limitations and status', into: 'README.md', marker: 'limitations' },
  { from: 'docs/profile.md', section: 'Configuration', into: 'README.md', marker: 'configuration' },
  { from: 'docs/profile.md', section: 'Language', into: 'README.md', marker: 'language' },
  { from: 'docs/mcp.md', section: 'MCP server', into: 'README.md', marker: 'mcp' },
  { from: 'docs/mcp.md', section: 'Plugins', into: 'README.md', marker: 'plugins' },
  { from: 'docs/mcp.md', section: 'Use as a library', into: 'README.md', marker: 'library' },

  { from: 'docs/index.ru.md', section: 'Возможности', into: 'README.ru.md', marker: 'features' },
  { from: 'docs/index.ru.md', section: 'Установка', into: 'README.ru.md', marker: 'installation' },
  { from: 'docs/index.ru.md', section: 'Быстрый старт', into: 'README.ru.md', marker: 'quickstart' },
  { from: 'docs/index.ru.md', section: 'Ограничения и статус', into: 'README.ru.md', marker: 'limitations' },
  { from: 'docs/profile.ru.md', section: 'Настройка', into: 'README.ru.md', marker: 'configuration' },
  { from: 'docs/profile.ru.md', section: 'Язык', into: 'README.ru.md', marker: 'language' },
  { from: 'docs/mcp.ru.md', section: 'MCP-сервер', into: 'README.ru.md', marker: 'mcp' },
  { from: 'docs/mcp.ru.md', section: 'Плагины', into: 'README.ru.md', marker: 'plugins' },
  { from: 'docs/mcp.ru.md', section: 'Использование как библиотеки', into: 'README.ru.md', marker: 'library' },
];

const isSwitcherLine = (l) =>
  l.startsWith('**English**') || l.startsWith('**Английская') || l.startsWith('[English]');

const strip = (text) => {
  const lines = text.split('\n').filter((l) => !isSwitcherLine(l));
  const first = lines.findIndex((l) => l.trim() !== '');
  if (first !== -1 && lines[first].startsWith('# ')) lines.splice(first, 1);
  return lines.join('\n').trim();
};

const rewriteLinks = (text, links = {}) =>
  Object.entries(links).reduce((t, [from, to]) => t.split(`](${from})`).join(`](${to})`), text);

export const sectionBody = (text, title) => {
  const lines = text.split('\n');
  const start = lines.findIndex((l) => l.trim() === `## ${title}`);
  if (start === -1) return null;
  const rest = lines.slice(start + 1);
  const end = rest.findIndex((l) => l.startsWith('## '));
  return (end === -1 ? rest : rest.slice(0, end)).join('\n').trim();
};

for (const p of PAGES) {
  const src = fs.readFileSync(path.join(root, p.from), 'utf8');
  const head =
    `---\ntitle: "${p.front.title}"\ndescription: "${p.front.description}"\n` +
    `sidebar:\n  label: ${p.front.label}\n  order: ${p.front.order}\n---\n\n` +
    `<!-- ${p.note(p.from)} -->\n\n`;
  fs.writeFileSync(path.join(root, p.to), head + rewriteLinks(strip(src), p.links) + '\n');
  console.log(`${p.from} -> ${p.to}`);
}

for (const inj of INJECTIONS) {
  const target = path.join(root, inj.into);
  const text = fs.readFileSync(target, 'utf8');
  const open = `<!-- ${inj.marker}:start -->`;
  const close = `<!-- ${inj.marker}:end -->`;
  const from = text.indexOf(open);
  const to = text.indexOf(close);
  if (from === -1 || to === -1) {
    throw new Error(`${inj.into}: markers ${open} ... ${close} not found`);
  }
  const body = sectionBody(fs.readFileSync(path.join(root, inj.from), 'utf8'), inj.section);
  if (body === null) {
    throw new Error(`${inj.from}: section "## ${inj.section}" not found`);
  }
  const next = `${text.slice(0, from + open.length)}\n\n${body}\n\n${text.slice(to)}`;
  fs.writeFileSync(target, next);
  console.log(`${inj.from} [${inj.section}] -> ${inj.into} (${inj.marker})`);
}
