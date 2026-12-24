// Copies the operator's legal pages (docs/legal) into the web build, so editing those files and rebuilding updates the site.
// Missing files are skipped with a warning: the page then says it has not been published (and the preflight fails).
import { copyFileSync, existsSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const source = join(root, '..', 'docs', 'legal');
const target = join(root, 'static', 'legal');
mkdirSync(target, { recursive: true });
for (const [from, to] of [['TERMS.md', 'terms.md'], ['PRIVACY.md', 'privacy.md'], ['DMCA.md', 'copyright.md']]) {
  const file = join(source, from);
  if (existsSync(file)) copyFileSync(file, join(target, to));
  else console.warn(`legal: ${file} not found, /legal/${to.replace('.md', '/')} will say it is not published`);
}
