import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { parse, compileScript } from '@vue/compiler-sfc';
import * as Vue from 'vue';
import { ElTooltip, ID_INJECTION_KEY } from 'element-plus';
import { renderToString } from 'vue/server-renderer';

async function renderHelp(props, slots) {
  const source = await readFile(new URL('../src/components/HelpTip.vue', import.meta.url), 'utf8').catch(() => '');
  assert.ok(source, 'the reusable HelpTip component must exist');
  const compiled = compileScript(parse(source).descriptor, { id: 'help-tip-test', inlineTemplate: true }).content;
  const bindings = { ElTooltip };
  const executable = compiled.replace(/^import \{([^}]+)\} from ["']vue["'];?$/gm, (_, imports) => {
    for (const name of imports.split(',')) {
      const [original, alias] = name.trim().split(/\s+as\s+/);
      bindings[alias || original] = Vue[original];
    }
    return '';
  }).replace(/^import .+$/gm, '').replace('export default', 'return');
  const component = Function(...Object.keys(bindings), executable)(...Object.values(bindings));
  let tooltip;
  const setup = component.setup;
  component.setup = (props, context) => {
    const render = setup(props, context);
    return (...args) => { tooltip = render(...args); return tooltip; };
  };
  const app = Vue.createSSRApp({ render: () => Vue.h(component, props, slots) });
  app.provide(ID_INJECTION_KEY, { prefix: 1, current: 0 });
  const html = await renderToString(app);
  return { tooltip, html };
}

test('help is reachable by pointer, keyboard and touch with an accessible non-submit trigger', async () => {
  const { tooltip, html } = await renderHelp({ label: '字段映射', content: '映射说明' });
  assert.equal(tooltip.type, ElTooltip);
  assert.deepEqual(tooltip.props.trigger, ['hover', 'focus', 'click']);
  assert.match(html, /<button[^>]*type="button"[^>]*aria-label="查看字段映射注意事项"/);
  const button = tooltip.children.default().find(node => node.type === 'button');
  assert.equal(typeof button.props.onKeydown, 'function', 'Escape needs a local handler so the parent drawer remains open');
  let stopped = false;
  button.props.onKeydown({ key: 'Tab', stopPropagation() { stopped = true; } });
  assert.equal(stopped, false);
  button.props.onKeydown({ key: 'Escape', stopPropagation() { stopped = true; } });
  assert.equal(stopped, true);
});

test('help presents its supplied content and supports structured content in a slot', async () => {
  for (const [props, slots, expected] of [
    [{ content: '空值默认跳过，0 和 false 有效。' }, undefined, '空值默认跳过，0 和 false 有效。'],
    [{ content: '备用说明' }, { default: () => Vue.h('p', '分段说明') }, '分段说明'],
  ]) {
    const { tooltip } = await renderHelp(props, slots);
    const html = await renderToString(Vue.createSSRApp({ render: () => Vue.h('div', tooltip.children.content()) }));
    assert.ok(html.includes(expected));
    if (slots) assert.ok(!html.includes('备用说明'));
  }
});
