const { render } = require('./markdown.js');

console.log('=== TEST 1: XSS Escape ===');
const xssInput = '<script>alert(1)</script> **bold** and <img src=x onerror=alert(1)>';
const xssOutput = render(xssInput);
console.log('Input:', xssInput);
console.log('Output:', xssOutput);
console.log('PASS:', xssOutput.includes('&lt;script&gt;') && xssOutput.includes('<strong>bold</strong>') && !xssOutput.includes('<script>'));

console.log('\n=== TEST 2: Headings ===');
const headingInput = '# H1\n## H2\n### H3\n#### H4';
const headingOutput = render(headingInput);
console.log('Output:', headingOutput);
console.log('PASS:', headingOutput.includes('<h1>H1</h1>') && headingOutput.includes('<h2>H2</h2>') && headingOutput.includes('<h3>H3</h3>') && headingOutput.includes('<h4>H4</h4>'));

console.log('\n=== TEST 3: Bold & Italic ===');
const boldInput = '**bold** *italic* __bold2__ _italic2_';
const boldOutput = render(boldInput);
console.log('Output:', boldOutput);
console.log('PASS:', boldOutput.includes('<strong>bold</strong>') && boldOutput.includes('<em>italic</em>'));

console.log('\n=== TEST 4: Inline Code ===');
const codeInput = 'Use `console.log()` to print';
const codeOutput = render(codeInput);
console.log('Output:', codeOutput);
console.log('PASS:', codeOutput.includes('<code>console.log()</code>'));

console.log('\n=== TEST 5: Safe Links ===');
const linkInput = '[Google](https://google.com) [Unsafe](javascript:alert(1)) [Relative](/path)';
const linkOutput = render(linkInput);
console.log('Output:', linkOutput);
// Safe https link should be rendered as <a>, unsafe javascript: and relative links should remain as plain text markdown
console.log('PASS:', linkOutput.includes('href="https://google.com"') &&
              linkOutput.includes('[Unsafe](javascript:alert(1))') &&
              linkOutput.includes('[Relative](/path)') &&
              linkOutput.includes('Google')); // Link text preserved

console.log('\n=== TEST 6: Unordered List ===');
const ulInput = '- Item 1\n- Item 2\n  - Nested';
const ulOutput = render(ulInput);
console.log('Output:', ulOutput);
console.log('PASS:', ulOutput.includes('<ul>') && ulOutput.includes('<li>Item 1</li>'));

console.log('\n=== TEST 7: Ordered List ===');
const olInput = '1. First\n2. Second\n3. Third';
const olOutput = render(olInput);
console.log('Output:', olOutput);
console.log('PASS:', olOutput.includes('<ol>') && olOutput.includes('<li>First</li>'));

console.log('\n=== TEST 8: GFM Table ===');
const tableInput = '| Name | Age |\n|------|-----|\n| Alice | 30 |\n| Bob | 25 |';
const tableOutput = render(tableInput);
console.log('Output:', tableOutput);
console.log('PASS:', tableOutput.includes('<table>') && tableOutput.includes('<th>Name</th>') && tableOutput.includes('<td>Alice</td>'));

console.log('\n=== TEST 9: Fenced Code Block ===');
const codeBlockInput = '```js\nconst x = 1;\n```';
const codeBlockOutput = render(codeBlockInput);
console.log('Output:', codeBlockOutput);
console.log('PASS:', codeBlockOutput.includes('code-block-wrapper') && codeBlockOutput.includes('code-copy-btn') && codeBlockOutput.includes('lang-js') && codeBlockOutput.includes('const x = 1;'));

console.log('\n=== TEST 10: Code Block without language ===');
const codeBlockNoLangInput = '```\nplain text\n```';
const codeBlockNoLangOutput = render(codeBlockNoLangInput);
console.log('Output:', codeBlockNoLangOutput);
console.log('PASS:', codeBlockNoLangOutput.includes('code-lang') && codeBlockNoLangOutput.includes('text') && codeBlockNoLangOutput.includes('plain text'));

console.log('\n=== All tests completed ===');