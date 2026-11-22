import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

export const ROOT = fileURLToPath(new URL('../', import.meta.url));
export const SOURCE = path.join(ROOT, 'frontend/src/data/produtos.js');
export const OUTPUT = path.join(ROOT, 'backend/app/data/totem_catalog.json');
export const CATEGORIES = Object.freeze(['Buquês', 'CoroasdeRosas', 'CoroasdeCampo']);

// Parse the approved Brazilian representation without floating-point arithmetic.
export function priceToCents(value) {
  if (typeof value !== 'string') throw new Error('Preço deve ser texto brasileiro');
  const match = /^R\$[ \u00a0]*(\d{1,3}(?:\.\d{3})+|\d+),(\d{2})$/.exec(value);
  if (!match) throw new Error(`Preço inválido: ${value}`);
  const cents = BigInt(match[1].replaceAll('.', '')) * 100n + BigInt(match[2]);
  if (cents <= 0n || cents > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new Error('Preço fora dos limites positivos seguros');
  }
  return Number(cents);
}

export function buildCatalog(products) {
  if (!Array.isArray(products)) throw new Error('Export produtos deve ser um array');
  const ids = new Set();
  const selected = [];
  for (const product of products) {
    if (!product || !Number.isSafeInteger(product.id) || product.id <= 0) {
      throw new Error('ID inválido');
    }
    if (ids.has(product.id)) throw new Error(`ID duplicado: ${product.id}`);
    ids.add(product.id);
    if (typeof product.category !== 'string' || !product.category.trim()) {
      throw new Error(`Categoria inválida: ${product.id}`);
    }
    if (!CATEGORIES.includes(product.category)) continue;
    if (typeof product.name !== 'string' || !product.name.trim()) {
      throw new Error(`Nome inválido: ${product.id}`);
    }
    selected.push({
      id: product.id,
      name: product.name,
      category: product.category,
      price: product.price,
      price_cents: priceToCents(product.price),
    });
  }
  for (const category of CATEGORIES) {
    if (!selected.some(product => product.category === category)) {
      throw new Error(`Categoria do TOTEM sem produtos: ${category}`);
    }
  }
  selected.sort((a, b) => a.id - b.id);
  const content = { schema_version: 1, currency: 'BRL', categories: CATEGORIES, products: selected };
  const version = createHash('sha256').update(JSON.stringify(content), 'utf8').digest('hex');
  return { ...content, version: `sha256:${version}` };
}

export function findProduct(catalog, id) {
  if (!Number.isSafeInteger(id) || id <= 0) throw new Error('ID inválido');
  const product = catalog.products.find(item => item.id === id);
  if (!product) throw new Error(`Produto inexistente ou não permitido no TOTEM: ${id}`);
  return product;
}

export const serialize = catalog => `${JSON.stringify(catalog, null, 2)}\n`;

export function verifyCatalog(existing, expected) {
  if (existing !== serialize(expected)) throw new Error('Catálogo ausente, alterado ou desatualizado. Execute o gerador.');
}

export async function readOfficialProducts() {
  // Evaluate only the trusted, repository-owned ES module; never load the seed.
  const source = await readFile(SOURCE, 'utf8');
  const module = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  return module.produtos;
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length > 1 || (args.length === 1 && args[0] !== '--check')) {
    throw new Error('Uso: node scripts/generate-totem-catalog.mjs [--check]');
  }
  const catalog = buildCatalog(await readOfficialProducts());
  if (args[0] === '--check') {
    verifyCatalog(await readFile(OUTPUT, 'utf8'), catalog);
    console.log(`Catálogo sincronizado: ${catalog.products.length} produtos, ${catalog.version}`);
  } else {
    await writeFile(OUTPUT, serialize(catalog), 'utf8');
    console.log(`Catálogo gerado: ${catalog.products.length} produtos, ${catalog.version}`);
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    console.error(error.message);
    if (process.argv.includes('--check')) {
      console.error('Build bloqueado: confira a origem e regenere o catálogo com `node scripts/generate-totem-catalog.mjs` na raiz do repositório (ou `node ../scripts/generate-totem-catalog.mjs` em frontend/). Depois execute novamente `npm run build`.');
    }
    process.exitCode = 1;
  });
}
