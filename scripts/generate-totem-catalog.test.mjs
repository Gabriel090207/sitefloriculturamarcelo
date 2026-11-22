import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import {
  ROOT, OUTPUT, CATEGORIES, priceToCents, buildCatalog, findProduct,
  serialize, verifyCatalog, readOfficialProducts,
} from './generate-totem-catalog.mjs';

const official = await readOfficialProducts();
const catalog = buildCatalog(official);

test('Brazilian prices convert exactly, including thousands and one real', () => {
  for (const [value, cents] of [['R$ 1,00', 100], ['R$ 0,01', 1], ['R$ 119,99', 11999], ['R$ 1.234,56', 123456], ['R$\u00a01.000,00', 100000]]) {
    assert.equal(priceToCents(value), cents);
  }
  assert.equal(priceToCents('R$ 0,10') + priceToCents('R$ 0,20'), 30);
});

test('invalid, fractional-cent and unsafe prices fail without rounding', () => {
  for (const value of [1, null, '', 'R$ 0,00', 'R$ -1,00', 'R$ 1,005', 'R$ 1.23,45', 'R$ 1.00', 'NaN', 'R$ 999999999999999999,99']) {
    assert.throws(() => priceToCents(value));
  }
});

test('IDs are unique and valid; invalid official fields fail', () => {
  assert.throws(() => buildCatalog([...official, official[0]]), /duplicado/);
  for (const patch of [{ id: 0 }, { id: '45' }, { name: '' }, { price: 'R$ 1,005' }, { category: '' }]) {
    assert.throws(() => buildCatalog([{ ...official[0], ...patch }, ...official.slice(1)]));
  }
});

test('only TOTEM products are included and all approved fields are preserved', () => {
  const allowed = official.filter(product => CATEGORIES.includes(product.category));
  assert.equal(catalog.products.length, 32);
  assert.equal(catalog.products.length, allowed.length);
  for (const product of allowed) {
    assert.deepEqual(findProduct(catalog, product.id), {
      id: product.id, name: product.name, category: product.category,
      price: product.price, price_cents: priceToCents(product.price),
    });
  }
  assert.equal(findProduct(catalog, 45).price_cents, 100);
  assert.throws(() => findProduct(catalog, 999999), /inexistente/);
  assert.throws(() => findProduct(catalog, 60), /não permitido/);
  assert.throws(() => findProduct(catalog, '45'), /inválido/);
});

test('category allowlist matches current TOTEM controls', async () => {
  const ui = await readFile(path.join(ROOT, 'frontend/src/totem/Totem.jsx'), 'utf8');
  const categories = [...ui.matchAll(/setCategoriaAtiva\('([^']+)'\)/g)].map(match => match[1]);
  assert.deepEqual([...new Set(categories)].sort(), [...CATEGORIES].sort());
});

test('generation is deterministic and checked-in artifact matches source', async () => {
  assert.equal(serialize(buildCatalog([...official].reverse())), serialize(catalog));
  verifyCatalog(await readFile(OUTPUT, 'utf8'), catalog);
});

test('check detects stale prices, names, categories, missing products and version', () => {
  for (const mutate of [
    c => { c.products[0].price_cents++; },
    c => { c.products[0].name += ' '; },
    c => { c.products[0].category = 'Arranjos'; },
    c => { c.products.pop(); },
    c => { c.version = 'stale'; },
  ]) {
    const changed = structuredClone(catalog);
    mutate(changed);
    assert.throws(() => verifyCatalog(serialize(changed), catalog), /desatualizado/);
  }
  const changedSource = official.map(product => product.id === 45 ? { ...product, price: 'R$ 2,00' } : product);
  assert.notEqual(buildCatalog(changedSource).version, catalog.version);
  assert.throws(() => verifyCatalog(serialize(catalog), buildCatalog(changedSource)));
});
