/**
 * XSS-Safe Markdown Renderer for HarnessMesh
 * Zero-dependency, HTML-escapes first, then parses Markdown
 * Supports: headings (#-####), bold, italic, inline code, safe links,
 * lists, GFM tables, fenced code blocks with copy button
 */

(function () {
  'use strict';

  /**
   * Escape HTML special characters to prevent XSS
   * @param {string} text - Text to escape
   * @returns {string} HTML-escaped text
   */
  function escapeHtml(text) {
    return text
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  /**
   * Check if a URL is safe (only http:// or https://)
   * @param {string} url - URL to validate
   * @returns {boolean} True if safe
   */
  function isSafeUrl(url) {
    try {
      const parsed = new URL(url);
      return parsed.protocol === 'http:' || parsed.protocol === 'https:';
    } catch {
      return false;
    }
  }

  /**
   * Parse inline Markdown elements (bold, italic, code, links)
   * @param {string} text - Already HTML-escaped text
   * @returns {string} HTML with inline elements parsed
   */
  function parseInline(text) {
    // Protect inline code spans and links from subsequent bold/italic parsing
    const protectedSpans = [];
    const stash = (html) => {
      const idx = protectedSpans.length;
      protectedSpans.push(html);
      return `\u0000SPAN${idx}\u0000`;
    };

    text = text.replace(/`([^`]+)`/g, (_match, code) => stash(`<code>${code}</code>`));

    // Process links [text](url) - only safe URLs (text & url are already HTML-escaped)
    text = text.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (match, linkText, url) => {
      const decodedUrl = url.replace(/&amp;/g, '&');
      if (isSafeUrl(decodedUrl)) {
        return stash(`<a href="${url}" target="_blank" rel="noopener noreferrer">${linkText}</a>`);
      }
      return match;
    });

    // Process bold (**text** or __text__ at word boundaries)
    text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    text = text.replace(/(?<![\w])__([^_]+)__(?![\w])/g, '<strong>$1</strong>');

    // Process italic (*text* or _text_ at word boundaries to preserve snake_case)
    text = text.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    text = text.replace(/(?<![\w])_([^_]+)_(?![\w])/g, '<em>$1</em>');

    // Restore protected inline code spans and links
    text = text.replace(/\u0000SPAN(\d+)\u0000/g, (_match, idx) => protectedSpans[Number(idx)]);

    return text;
  }

  /**
   * Parse a fenced code block
   * @param {string} lang - Language identifier
   * @param {string} code - Code content (already escaped)
   * @returns {string} HTML for code block with copy button
   */
  function renderCodeBlock(lang, code) {
    const langClass = lang ? `lang-${escapeHtml(lang)}` : '';
    const langLabel = lang ? escapeHtml(lang) : 'text';
    return `<div class="code-block-wrapper">
      <div class="code-block-header">
        <span class="code-lang">${langLabel}</span>
        <button type="button" class="code-copy-btn">Copy</button>
      </div>
      <pre><code class="${langClass}">${code}</code></pre>
    </div>`;
  }

  /**
   * Parse a GFM table
   * @param {string[]} rows - Table rows (already split by |)
   * @returns {string} HTML table
   */
  function renderTable(rows) {
    if (rows.length < 2) return '';

    const headerCells = rows[0].split('|').map(c => c.trim()).filter(c => c);
    const separator = rows[1].split('|').map(c => c.trim()).filter(c => c);
    const isValidSeparator = separator.every(c => /^:?-+:?$/.test(c));

    if (!isValidSeparator || headerCells.length !== separator.length) {
      return ''; // Not a valid GFM table
    }

    let html = '<table><thead><tr>';
    headerCells.forEach(cell => {
      html += `<th>${parseInline(escapeHtml(cell))}</th>`;
    });
    html += '</tr></thead><tbody>';

    for (let i = 2; i < rows.length; i++) {
      const cells = rows[i].split('|').map(c => c.trim()).filter(c => c);
      if (cells.length !== headerCells.length) continue;
      html += '<tr>';
      cells.forEach(cell => {
        html += `<td>${parseInline(escapeHtml(cell))}</td>`;
      });
      html += '</tr>';
    }
    html += '</tbody></table>';
    return html;
  }

  /**
   * Parse list items (unordered or ordered)
   * @param {string[]} lines - Lines to parse
   * @param {number} startIndex - Starting index
   * @returns {{html: string, nextIndex: number}} Parsed HTML and next line index
   */
  function parseList(lines, startIndex) {
    const items = [];
    let i = startIndex;
    const ordered = /^\d+\.\s/.test(lines[startIndex]);

    while (i < lines.length) {
      const line = lines[i];
      const match = ordered ? line.match(/^\d+\.\s(.*)$/) : line.match(/^[*+-]\s(.*)$/);
      if (!match) break;

      let itemContent = match[1];
      i++;

      // Check for continuation lines (indented)
      while (i < lines.length && /^\s{4,}/.test(lines[i])) {
        itemContent += '\n' + lines[i].trimStart();
        i++;
      }

      items.push(`<li>${parseInline(escapeHtml(itemContent))}</li>`);
    }

    const tag = ordered ? 'ol' : 'ul';
    return { html: `<${tag}>${items.join('')}</${tag}>`, nextIndex: i };
  }

  /**
   * Main render function
   * @param {string} markdown - Raw markdown text
   * @returns {string} Rendered HTML
   */
  function render(markdown) {
    if (!markdown || typeof markdown !== 'string') return '';

    // First, escape ALL HTML to prevent XSS
    const lines = markdown.split('\n');
    const output = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Headings (# to ####)
      const headingMatch = line.match(/^(#{1,4})\s+(.*)$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const content = parseInline(escapeHtml(headingMatch[2]));
        output.push(`<h${level}>${content}</h${level}>`);
        i++;
        continue;
      }

      // Fenced code blocks
      const fenceMatch = line.match(/^```(\w*)$/);
      if (fenceMatch) {
        const lang = fenceMatch[1];
        const codeLines = [];
        i++; // Skip opening fence
        while (i < lines.length && !lines[i].match(/^```$/)) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // Skip closing fence
        const code = escapeHtml(codeLines.join('\n'));
        output.push(renderCodeBlock(lang, code));
        continue;
      }

      // Tables (GFM)
      if (line.includes('|') && i + 1 < lines.length && lines[i + 1].includes('|')) {
        const tableLines = [];
        let j = i;
        while (j < lines.length && lines[j].includes('|')) {
          tableLines.push(lines[j]);
          j++;
        }
        const tableHtml = renderTable(tableLines);
        if (tableHtml) {
          output.push(tableHtml);
          i = j;
          continue;
        }
        // Not a valid table, fall through
      }

      // Lists
      if (line.match(/^([*+-]|\d+\.)\s/)) {
        const { html, nextIndex } = parseList(lines, i);
        output.push(html);
        i = nextIndex;
        continue;
      }

      // Paragraph (non-empty line)
      if (line.trim() !== '') {
        // Collect consecutive non-empty lines as a paragraph
        const paraLines = [line];
        i++;
        while (i < lines.length && lines[i].trim() !== '' &&
               !lines[i].match(/^#{1,4}\s/) &&
               !lines[i].match(/^```/) &&
               !lines[i].match(/^([*+-]|\d+\.)\s/) &&
               !(lines[i].includes('|') && i + 1 < lines.length && lines[i + 1].includes('|'))) {
          paraLines.push(lines[i]);
          i++;
        }
        const paraContent = parseInline(escapeHtml(paraLines.join(' ')));
        output.push(`<p>${paraContent}</p>`);
        continue;
      }

      // Empty line - skip
      i++;
    }

    return output.join('\n');
  }

  // Export for browser and Node.js
  const HarnessMarkdown = { render };

  if (typeof window !== 'undefined') {
    window.HarnessMarkdown = HarnessMarkdown;
  }
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = HarnessMarkdown;
  }
})();