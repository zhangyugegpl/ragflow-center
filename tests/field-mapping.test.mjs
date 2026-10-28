import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, ref, toRaw, watch } from 'vue';

const source = (await readFile(new URL('../src/components/FieldMapping.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
test('download field mapping validation accepts omitted key and timestamp but requires name and URL', t => {
  const props = { modelValue: { file_name: 'filename', file_url: 'url' }, mode: 'download', columns: [] };
  let exposed;
  const bindings = { computed, ref, toRaw, watch, defineProps: () => props, defineEmits: () => () => {}, defineExpose: value => { exposed = value; } };
  const scope = effectScope();
  t.after(() => scope.stop());
  scope.run(() => Function(...Object.keys(bindings), source)(...Object.values(bindings)));
  assert.deepEqual(exposed.validate(), []);
  delete props.modelValue.file_name;
  assert.ok(exposed.validate().length);
  props.modelValue.file_name = 'filename';
  delete props.modelValue.file_url;
  assert.ok(exposed.validate().length);
});
