import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { applyAppearance, readAppearance, setAppearance } from '../src/appearance.mjs';
function documentRoot() {
  const classes = new Set();
  return { classes, style: {}, classList: { toggle(name, active) { if (active) classes.add(name); else classes.delete(name); } } };
}

test('appearance restoration accepts a saved dark setting and safely defaults to light', () => {
  assert.equal(readAppearance({ getItem: () => 'dark' }), 'dark');
  assert.equal(readAppearance({ getItem: () => 'unexpected' }), 'light');
  assert.equal(readAppearance({ getItem() { throw new Error('storage blocked'); } }), 'light');
});

test('appearance applies before mounting and updates both document class and native control scheme', () => {
  const root = documentRoot();
  applyAppearance('dark', root);
  assert.equal(root.classes.has('dark'), true);
  assert.equal(root.style.colorScheme, 'dark');
  applyAppearance('light', root);
  assert.equal(root.classes.has('dark'), false);
  assert.equal(root.style.colorScheme, 'light');
});

test('changing appearance saves the choice while a storage failure still applies it', () => {
  const saved = [], root = documentRoot();
  setAppearance('dark', { setItem: (...args) => saved.push(args) }, root);
  assert.deepEqual(saved, [['ragflow-appearance', 'dark']]);
  setAppearance('light', { setItem() { throw new Error('storage blocked'); } }, root);
  assert.equal(root.classes.has('dark'), false);
  assert.equal(root.style.colorScheme, 'light');
});

const css = await readFile(new URL('../src/style.css', import.meta.url), 'utf8');
const rules = [...css.matchAll(/([^{}]+)\{([^{}]+)\}/g)];
function declarations(block) {
  return Object.fromEntries([...block.matchAll(/([\w-]+):\s*([^;{}]+)\s*;/g)].map(match => [match[1], match[2].trim()]));
}
function rule(selector) {
  return Object.assign({}, ...rules.filter(match => match[1].split(',').map(value => value.trim()).includes(selector)).map(match => declarations(match[2])));
}
function color(value, tokens) {
  if (value?.startsWith('var(')) return color(tokens[value.slice(4, -1)], tokens);
  assert.match(value || '', /^#[\da-f]{3}(?:[\da-f]{3})?$/i, 'expected a theme color');
  return value.length === 4 ? `#${[...value.slice(1)].map(channel => channel + channel).join('')}` : value;
}
function luminance(hex) {
  const rgb = hex.slice(1).match(/../g).map(value => parseInt(value, 16) / 255).map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4);
  return rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722;
}
function contrast(foreground, background) {
  const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
  return (values[0] + .05) / (values[1] + .05);
}
function tokens(dark) { return { ...rule(':root'), ...(dark ? rule('html.dark') : {}) }; }

test('both themes use neutral black white and gray outside success warning and failure states', () => {
  const neutralStyles = css.replace(/--(?:danger|el-color-(?:success|warning|danger|error)[\w-]*):[^;{}]+;/g, '');
  for (const match of neutralStyles.matchAll(/#([\da-f]{3,8})\b/gi)) {
    const rgb = match[1].length <= 4 ? [...match[1].slice(0, 3)] : match[1].slice(0, 6).match(/../g);
    assert.ok(rgb.every(channel => channel.toLowerCase() === rgb[0].toLowerCase()), `${match[0]} introduces a hue outside a semantic state`);
  }
  for (const match of neutralStyles.matchAll(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/g)) {
    assert.equal(match[1], match[2], `${match[0]} must be neutral`);
    assert.equal(match[2], match[3], `${match[0]} must be neutral`);
  }
  const light = tokens(false), dark = tokens(true);
  for (const property of ['--background', '--surface', '--sidebar']) assert.equal(color(light[property], light), '#ffffff');
  assert.ok(luminance(color(dark['--background'], dark)) < .01);
  assert.ok(luminance(color(light['--primary'], light)) < .01);
  assert.ok(luminance(color(dark['--primary'], dark)) > .8);
});

test('both themes body helper and primary control text meet normal text contrast', () => {
  for (const dark of [false, true]) {
    const theme = tokens(dark);
    for (const [foreground, background] of [['--text', '--surface'], ['--text', '--background'], ['--muted', '--surface'], ['--muted', '--surface-soft'], ['--on-primary', '--primary']]) {
      assert.ok(contrast(color(theme[foreground], theme), color(theme[background], theme)) >= 4.5, `${dark ? 'dark' : 'light'} ${foreground} against ${background} must meet 4.5:1`);
    }
  }
});

test('dark uses pure black surfaces and pure white main text across app and Element Plus controls', () => {
  const dark = tokens(true);
  const surfaces = ['--background', '--surface', '--surface-soft', '--sidebar', '--accent-soft', '--avatar-bg', '--demo-surface', '--el-bg-color', '--el-bg-color-page', '--el-bg-color-overlay', '--el-fill-color', '--el-fill-color-light', '--el-fill-color-lighter', '--el-fill-color-extra-light', '--el-fill-color-dark', '--el-fill-color-darker', '--el-fill-color-blank', '--el-disabled-bg-color', '--el-color-primary-light-9', '--el-color-info-light-9'];
  for (const property of surfaces) assert.equal(color(dark[property], dark), '#000000', `${property} must not introduce a gray surface`);
  for (const property of ['--text', '--el-text-color-primary', '--el-text-color-regular']) assert.equal(color(dark[property], dark), '#ffffff');
  for (const property of ['--muted', '--el-text-color-secondary', '--el-text-color-placeholder']) assert.ok(contrast(color(dark[property], dark), '#000000') >= 15, `${property} must remain bright against black`);
  assert.equal(color(dark['--primary'], dark), '#ffffff');
  assert.equal(color(dark['--on-primary'], dark), '#000000');
  for (const selector of ['.topbar', '.panel', '.sidebar', '.login-intro', '.login-form-wrap', '.json-view', '.nav-item.active']) assert.equal(color(rule(selector).background, dark), '#000000', `${selector} must use the black surface`);
  assert.equal(color(rule('html.dark .el-alert')['--el-alert-bg-color'], dark), '#000000');
  assert.equal(color(rule('html.dark .el-empty')['--el-empty-fill-color-0'], dark), '#000000');
});

test('sidebar brand navigation and login copy remain readable on both neutral themes', () => {
  const pairs = [['.sidebar', '.sidebar'], ['.brand', '.sidebar'], ['.brand small', '.sidebar'], ['.brand-mark', '.brand-mark'], ['.nav-label', '.sidebar'], ['.nav-item', '.sidebar'], ['.nav-item small', '.sidebar'], ['.nav-item.active', '.nav-item.active'], ['.nav-item.active small', '.nav-item.active'], ['.logout', '.sidebar'], ['.instance-card small', '.sidebar'], ['.login-intro', '.login-intro'], ['.login-copy p', '.login-intro'], ['.login-line', '.login-intro'], ['.login-foot', '.login-intro']];
  for (const dark of [false, true]) {
    const theme = tokens(dark);
    for (const [foreground, background] of pairs) {
      assert.ok(contrast(color(rule(foreground).color, theme), color(rule(background).background, theme)) >= 4.5, `${dark ? 'dark' : 'light'} ${foreground} must remain readable`);
    }
  }
});
