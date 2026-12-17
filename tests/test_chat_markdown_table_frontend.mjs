import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';

const source = await readFile(new URL('../src/rotor/frontend/pages/chat.js', import.meta.url), 'utf8');

// renderMarkdown and its helpers are module-private, so lift the three
// functions out of the page source instead of exporting them for a test.
function loadMarkdown() {
  const escapeHtml = (value) => String(value ?? '')
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const body = source.slice(
    source.indexOf('function inlineMarkdown('),
    source.indexOf('function messageMarkup('),
  );
  const context = vm.createContext({ escapeHtml });
  vm.runInContext(`${body}\nthis.renderMarkdown = renderMarkdown;`, context);
  return context.renderMarkdown;
}

const renderMarkdown = loadMarkdown();

test('renders a pipe table with header and body cells', () => {
  const html = renderMarkdown([
    '| 工具 | 用途 |',
    '| :--- | :--- |',
    '| Hugging Face Transformers | 训练模型、处理数据 |',
    '| vLLM | 部署大模型教师 |',
  ].join('\n'));

  assert.match(html, /<table>/);
  assert.match(html, /<thead><tr><th>工具<\/th><th>用途<\/th><\/tr><\/thead>/);
  assert.match(html, /<tbody>/);
  assert.match(html, /<td>Hugging Face Transformers<\/td><td>训练模型、处理数据<\/td>/);
  assert.match(html, /<td>vLLM<\/td><td>部署大模型教师<\/td>/);
  assert.match(html, /<\/tbody><\/table>/);
});

test('wraps the table in the scroll shell used by other pages', () => {
  const html = renderMarkdown('| a | b |\n| --- | --- |\n| 1 | 2 |');
  assert.match(html, /^<div class="table-wrap"><div class="table-scroll"><table>/);
  assert.match(html, /<\/table><\/div><\/div>$/);
});

test('honours alignment separators of every form', () => {
  for (const separator of ['| --- | --- |', '|:--|--:|', '| :-: | :-: |', '|---|:---:|']) {
    const html = renderMarkdown(`| a | b |\n${separator}\n| 1 | 2 |`);
    assert.match(html, /<table>/, `separator ${separator} should start a table`);
  }
});

test('a table without a body row still renders its header', () => {
  const html = renderMarkdown('| 只有表头 | 两列 |\n| --- | --- |');
  assert.match(html, /<th>只有表头<\/th>/);
  assert.doesNotMatch(html, /<tbody>/);
});

test('inline markup inside cells is still applied', () => {
  const html = renderMarkdown('| name | note |\n| --- | --- |\n| `code` | **bold** |');
  assert.match(html, /<td><code>code<\/code><\/td>/);
  assert.match(html, /<td><strong>bold<\/strong><\/td>/);
});

test('cell content is escaped rather than interpreted as markup', () => {
  const html = renderMarkdown('| a | b |\n| --- | --- |\n| <script>x</script> | ok |');
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test('prose containing pipes is not turned into a table', () => {
  const html = renderMarkdown('a | b 只是普通文本');
  assert.doesNotMatch(html, /<table>/);
  assert.match(html, /<p>/);
});

test('a header row without a separator stays a paragraph', () => {
  const html = renderMarkdown('| 工具 | 用途 |\n| 不是分隔行 | 保留文本 |');
  assert.doesNotMatch(html, /<table>/);
  assert.match(html, /<p>\| 工具 \| 用途 \|<\/p>/);
});

test('text after the table is rendered as its own block', () => {
  const html = renderMarkdown('| a |\n| --- |\n| 1 |\n\n后面的一段话');
  assert.match(html, /<\/table>/);
  assert.match(html, /<p>后面的一段话<\/p>/);
});

test('a list before a table is closed first', () => {
  const html = renderMarkdown('- 第一项\n- 第二项\n| a | b |\n| --- | --- |\n| 1 | 2 |');
  assert.match(html, /<\/ul><div class="table-wrap">/);
});

test('table parsing does not swallow a following code block', () => {
  const html = renderMarkdown('| a |\n| --- |\n| 1 |\n```js\nconst x = 1;\n```');
  assert.match(html, /<\/table>/);
  assert.match(html, /<pre>.*<code>const x = 1;<\/code><\/pre>/s);
  assert.doesNotMatch(html, /<td>```js<\/td>/);
});
