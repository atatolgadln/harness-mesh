/**
 * XSS-Safe Markdown Renderer for HarnessMesh
 * Zero-dependency, HTML-escapes first, then parses Markdown
 * Supports: headings (#-####), bold, italic, inline code, safe links,
 * lists, GFM tables, fenced code blocks with copy button, Mermaid diagrams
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
   * Render a Mermaid diagram as offline SVG
   * @param {string} mermaidCode - Raw mermaid code
   * @returns {string} HTML with SVG diagram and view source toggle
   */
  function renderMermaidDiagram(mermaidCode) {
    const escapedCode = escapeHtml(mermaidCode.trim());
    const diagramId = 'mermaid-' + Math.random().toString(36).slice(2, 10);
    
    // Parse mermaid and generate SVG
    const svgHtml = parseMermaidToSVG(mermaidCode);
    
    return `
      <div class="mermaid-diagram-card" data-diagram-id="${diagramId}">
        <div class="mermaid-diagram-header">
          <span class="mermaid-diagram-title">Mermaid Diagram</span>
          <button type="button" class="mermaid-toggle-source" aria-label="Toggle source" data-target="${diagramId}-source">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
              <polyline points="16 18 22 12 16 6"></polyline>
              <polyline points="8 6 2 12 8 18"></polyline>
            </svg>
            <span>View Source</span>
          </button>
        </div>
        <div class="mermaid-diagram-content">
          ${svgHtml}
        </div>
        <pre class="mermaid-source" id="${diagramId}-source" hidden><code>${escapedCode}</code></pre>
      </div>
    `;
  }

  /**
   * Parse Mermaid code to offline SVG (supports graph, flowchart, sequenceDiagram)
   * @param {string} code - Raw mermaid code
   * @returns {string} SVG HTML or fallback
   */
  function parseMermaidToSVG(code) {
    const lines = code.trim().split('\n');
    if (lines.length === 0) return renderMermaidFallback(code, 'Empty diagram');

    const firstLine = lines[0].trim().toLowerCase();
    
    // Detect diagram type
    if (firstLine.startsWith('graph ') || firstLine.startsWith('flowchart ')) {
      return parseFlowchartToSVG(lines);
    } else if (firstLine.startsWith('sequencediagram')) {
      return parseSequenceDiagramToSVG(lines);
    } else {
      return renderMermaidFallback(code, `Unsupported diagram type: ${firstLine.split(' ')[0]}`);
    }
  }

  /**
   * Render fallback for unsupported/failed diagrams
   */
  function renderMermaidFallback(code, reason) {
    const escaped = escapeHtml(code);
    return `
      <div class="mermaid-fallback">
        <div class="mermaid-fallback-icon">⚠</div>
        <div class="mermaid-fallback-message">Unable to render diagram</div>
        <div class="mermaid-fallback-reason">${escapeHtml(reason)}</div>
        <details class="mermaid-fallback-details">
          <summary>Show raw Mermaid code</summary>
          <pre><code>${escaped}</code></pre>
        </details>
      </div>
    `;
  }

  /**
   * Parse flowchart/graph (TD, LR, TB, RL) to SVG
   */
  function parseFlowchartToSVG(lines) {
    // Parse direction
    const firstLine = lines[0].trim().toLowerCase();
    let direction = 'TD'; // Top-Down default
    if (firstLine.includes('lr') || firstLine.includes('left')) direction = 'LR';
    else if (firstLine.includes('tb') || firstLine.includes('top')) direction = 'TB';
    else if (firstLine.includes('rl') || firstLine.includes('right')) direction = 'RL';
    else if (firstLine.includes('bt') || firstLine.includes('bottom')) direction = 'BT';

    // Parse nodes and edges
    const nodes = new Map(); // id -> {id, label, shape}
    const edges = []; // {from, to, label}
    
    // First pass: collect all node definitions from all lines
    // Node definition patterns: id[label], id[[label]], id(label), id((label)), id>label], id{label}
    const nodeDefRegex = /([a-zA-Z][a-zA-Z0-9_]*)\s*(\[\[?([^\]]+)\]\]?|\(\(?([^)]+)\)\)?|>([^\]]+)\]|\{([^}]+)\})/g;
    
    for (let i = 1; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line || line.startsWith('%%') || line.startsWith('%')) continue;
      if (line.startsWith('subgraph') || line === 'end') continue;
      if (line.startsWith('classDef') || line.startsWith('class ')) continue;
      if (line.startsWith('click ')) continue;
      if (line.startsWith('style ')) continue;
      if (line.startsWith('linkStyle ')) continue;
      
      // Extract node definitions
      let nodeMatch;
      while ((nodeMatch = nodeDefRegex.exec(line)) !== null) {
        const id = nodeMatch[1];
        const label = (nodeMatch[3] || nodeMatch[4] || nodeMatch[5] || nodeMatch[6] || id).trim();
        let shape = 'rect';
        if (line.includes('[[') && line.includes(']]')) shape = 'rect';
        else if (line.includes('(') && line.includes(')')) shape = 'round';
        else if (line.includes('>') && line.includes(']')) shape = 'flag';
        else if (line.includes('{') && line.includes('}')) shape = 'diamond';
        // Only set if not already set, or update label if we have a better one
        if (!nodes.has(id) || nodes.get(id).label === id) {
          nodes.set(id, { id, label: label || id, shape });
        }
      }
    }
    
    // Second pass: collect edges
    // Edge pattern: from_id[label] -->|edge_label| to_id[label]
    // We need to extract just the IDs (alphanumeric part before any brackets/parentheses)
    // This regex matches: A[Start] --> B[End] or A --> B or A -->|label| B
    const edgeRegex = /([a-zA-Z][a-zA-Z0-9_]*)\s*(?:\[[^\]]*\]|\([^)]*\)|\{[^}]*\})?\s*(--->|-->|---|\.\.\>|\.\.\.|==>|===)\s*(\|([^|]+)\|)?\s*([a-zA-Z][a-zA-Z0-9_]*)\s*(?:\[[^\]]*\]|\([^)]*\)|\{[^}]*\})?/g;
    
    for (let i = 1; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line || line.startsWith('%%') || line.startsWith('%')) continue;
      if (line.startsWith('subgraph') || line === 'end') continue;
      if (line.startsWith('classDef') || line.startsWith('class ')) continue;
      if (line.startsWith('click ')) continue;
      if (line.startsWith('style ')) continue;
      if (line.startsWith('linkStyle ')) continue;
      
      // Extract edges
      let edgeMatch;
      while ((edgeMatch = edgeRegex.exec(line)) !== null) {
        const from = edgeMatch[1];
        const to = edgeMatch[6];
        const label = edgeMatch[5] ? edgeMatch[5].slice(1, -1) : '';
        edges.push({ from, to, label });
        // Ensure nodes exist (only if not already defined with a label)
        if (!nodes.has(from)) nodes.set(from, { id: from, label: from, shape: 'rect' });
        if (!nodes.has(to)) nodes.set(to, { id: to, label: to, shape: 'rect' });
      }
    }
    
    // Deduplicate edges (same from-to pair)
    const uniqueEdges = [];
    const seenEdges = new Set();
    for (const edge of edges) {
      const key = `${edge.from}->${edge.to}`;
      if (!seenEdges.has(key)) {
        seenEdges.add(key);
        uniqueEdges.push(edge);
      }
    }
    edges.length = 0;
    edges.push(...uniqueEdges);

    if (nodes.size === 0 && edges.length === 0) {
      return renderMermaidFallback(lines.join('\n'), 'No valid nodes or edges found');
    }

    // Filter out nodes with empty IDs (spurious matches)
    for (const [id, node] of nodes.entries()) {
      if (!id || id.trim() === '') {
        nodes.delete(id);
      }
    }
    return generateFlowchartSVG(nodes, edges, direction);
  }

  /**
   * Generate SVG for flowchart
   */
  function generateFlowchartSVG(nodes, edges, direction) {
    // Simple layout algorithm - arrange nodes in a grid/flow
    const nodeArray = Array.from(nodes.values());
    const nodeCount = nodeArray.length;
    
    // Constants for layout
    const NODE_WIDTH = 160;
    const NODE_HEIGHT = 60;
    const H_SPACING = 220;
    const V_SPACING = 120;
    const PADDING = 40;

    // Assign positions (simple grid layout)
    const cols = direction === 'LR' || direction === 'RL' ? Math.max(1, Math.ceil(Math.sqrt(nodeCount))) : 3;
    const rows = direction === 'TD' || direction === 'BT' ? Math.max(1, Math.ceil(Math.sqrt(nodeCount))) : 3;
    
    const positions = new Map();
    nodeArray.forEach((node, idx) => {
      let col, row;
      if (direction === 'LR' || direction === 'RL') {
        row = idx % rows;
        col = Math.floor(idx / rows);
      } else {
        col = idx % cols;
        row = Math.floor(idx / cols);
      }
      if (direction === 'RL') col = cols - 1 - col;
      if (direction === 'BT') row = rows - 1 - row;
      
      const x = PADDING + col * H_SPACING + NODE_WIDTH / 2;
      const y = PADDING + row * V_SPACING + NODE_HEIGHT / 2;
      positions.set(node.id, { x, y });
    });

    // Calculate SVG dimensions
    let maxX = PADDING * 2, maxY = PADDING * 2;
    positions.forEach(pos => {
      maxX = Math.max(maxX, pos.x + NODE_WIDTH / 2 + PADDING);
      maxY = Math.max(maxY, pos.y + NODE_HEIGHT / 2 + PADDING);
    });

    // Build SVG
    let svg = `<svg viewBox="0 0 ${maxX} ${maxY}" class="mermaid-svg" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Mermaid flowchart">`;
    svg += '<defs>';
    svg += '<marker id="arrowhead" markerWidth="10" markerHeight="7" refX="9" refY="3.5" orient="auto"><polygon points="0 0, 10 3.5, 0 7" fill="#60cdff"/></defs>';
    svg += '</defs>';

    // Draw edges first (so they're behind nodes)
    edges.forEach(edge => {
      const fromPos = positions.get(edge.from);
      const toPos = positions.get(edge.to);
      if (!fromPos || !toPos) return;

      const isDotted = edge.label ? false : false; // Could check edge type
      const strokeStyle = 'stroke="#60cdff" stroke-width="2" fill="none" marker-end="url(#arrowhead)"';
      const dashStyle = isDotted ? 'stroke-dasharray="5,5"' : '';

      // Calculate connection points (center of node edges)
      const dx = toPos.x - fromPos.x;
      const dy = toPos.y - fromPos.y;
      
      // Simple straight line with slight curve for readability
      const mx = (fromPos.x + toPos.x) / 2;
      const my = (fromPos.y + toPos.y) / 2;
      
      svg += `<path d="M${fromPos.x} ${fromPos.y} Q${mx} ${fromPos.y} ${mx} ${my} Q${mx} ${toPos.y} ${toPos.x} ${toPos.y}" ${strokeStyle} ${dashStyle}/>`;
      
      // Edge label
      if (edge.label) {
        const lblEscaped = escapeHtml(edge.label);
        svg += `<text x="${mx}" y="${my - 5}" text-anchor="middle" font-size="11" fill="#c8c8c8" font-family="Segoe UI Variable, sans-serif" paint-order="stroke" stroke="#1c1c1c" stroke-width="3">${lblEscaped}</text>`;
      }
    });

    // Draw nodes
    nodeArray.forEach(node => {
      const pos = positions.get(node.id);
      if (!pos) return;
      
      const x = pos.x - NODE_WIDTH / 2;
      const y = pos.y - NODE_HEIGHT / 2;
      const label = escapeHtml(node.label || node.id || '');
      
      let nodeHtml = '';
      const radius = 8;
      const stroke = '#60cdff';
      const fill = 'rgba(28,28,28,0.95)';
      const textColor = '#ffffff';
      
      if (node.shape === 'round') {
        // Rounded rectangle (stadium shape)
        const rx = NODE_WIDTH / 2;
        nodeHtml = `<rect x="${x}" y="${y}" width="${NODE_WIDTH}" height="${NODE_HEIGHT}" rx="${rx}" ry="${rx}" fill="${fill}" stroke="${stroke}" stroke-width="2"/>`;
      } else if (node.shape === 'diamond') {
        // Diamond
        const cx = pos.x, cy = pos.y;
        const hw = NODE_WIDTH / 2, hh = NODE_HEIGHT / 2;
        nodeHtml = `<path d="M${cx} ${cy - hh} L${cx + hw} ${cy} L${cx} ${cy + hh} L${cx - hw} ${cy} Z" fill="${fill}" stroke="${stroke}" stroke-width="2"/>`;
      } else if (node.shape === 'flag') {
        // Flag shape (asymmetric)
        nodeHtml = `<path d="M${x} ${y} L${x + NODE_WIDTH - 15} ${y} L${x + NODE_WIDTH} ${y + NODE_HEIGHT / 2} L${x + NODE_WIDTH - 15} ${y + NODE_HEIGHT} L${x} ${y + NODE_HEIGHT} Z" fill="${fill}" stroke="${stroke}" stroke-width="2"/>`;
      } else {
        // Default rectangle with rounded corners
        nodeHtml = `<rect x="${x}" y="${y}" width="${NODE_WIDTH}" height="${NODE_HEIGHT}" rx="${radius}" ry="${radius}" fill="${fill}" stroke="${stroke}" stroke-width="2"/>`;
      }
      
      // Node label - handle multi-line
      const lines = label.split('\n');
      const lineHeight = 16;
      const totalHeight = lines.length * lineHeight;
      const startY = pos.y - totalHeight / 2 + lineHeight / 2;
      
      lines.forEach((line, li) => {
        const lineY = startY + li * lineHeight;
        nodeHtml += `<text x="${pos.x}" y="${lineY}" text-anchor="middle" dominant-baseline="middle" font-size="12" fill="${textColor}" font-family="Segoe UI Variable, sans-serif" font-weight="500">${escapeHtml(line)}</text>`;
      });
      
      svg += `<g class="mermaid-node" data-id="${escapeHtml(node.id || '')}">${nodeHtml}</g>`;
    });

    svg += '</svg>';
    return svg;
  }

  /**
   * Parse sequence diagram to SVG
   */
  function parseSequenceDiagramToSVG(lines) {
    // Simple sequence diagram parser
    const participants = new Map(); // name -> {name, order}
    const messages = []; // {from, to, type, label}
    let participantOrder = 0;

    // Patterns
    const participantPattern = /^(participant|actor)\s+([a-zA-Z][a-zA-Z0-9_]*)\s*(?:as\s+["']([^"']+)["'])?/i;
    const messagePattern = /([a-zA-Z][a-zA-Z0-9_]*)\s*(->>|-->>|->|-->|-x|--x)\s*([a-zA-Z][a-zA-Z0-9_]*):\s*(.+)/;

    for (let i = 1; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line || line.startsWith('%%')) continue;
      if (line.startsWith('autonumber') || line.startsWith('box') || line === 'end') continue;

      // Participant
      const partMatch = line.match(participantPattern);
      if (partMatch) {
        const name = partMatch[2];
        const alias = partMatch[3] || name;
        if (!participants.has(name)) {
          participants.set(name, { name, alias, order: participantOrder++ });
        }
        continue;
      }

      // Message
      const msgMatch = line.match(messagePattern);
      if (msgMatch) {
        const from = msgMatch[1];
        const arrow = msgMatch[2];
        const to = msgMatch[3];
        const label = msgMatch[4].trim();
        
        let type = 'solid';
        if (arrow.includes('--')) type = 'dashed';
        if (arrow.includes('x')) type = 'cross';
        if (arrow.includes('>>')) type = 'filled';
        
        // Auto-add participants if not declared
        if (!participants.has(from)) participants.set(from, { name: from, alias: from, order: participantOrder++ });
        if (!participants.has(to)) participants.set(to, { name: to, alias: to, order: participantOrder++ });
        
        messages.push({ from, to, type, label: escapeHtml(label) });
      }
    }

    if (participants.size === 0 && messages.length === 0) {
      return renderMermaidFallback(lines.join('\n'), 'No valid participants or messages found');
    }

    return generateSequenceSVG(participants, messages);
  }

  /**
   * Generate SVG for sequence diagram
   */
  function generateSequenceSVG(participants, messages) {
    const participantArray = Array.from(participants.values()).sort((a, b) => a.order - b.order);
    const pCount = participantArray.length;
    
    const PARTICIPANT_WIDTH = 140;
    const PARTICIPANT_HEIGHT = 50;
    const H_SPACING = 200;
    const V_SPACING = 80;
    const TOP_MARGIN = 60;
    const LEFT_MARGIN = 60;
    const LIFELINE_HEIGHT = Math.max(300, messages.length * V_SPACING + 100);
    
    const totalWidth = LEFT_MARGIN * 2 + (pCount - 1) * H_SPACING + PARTICIPANT_WIDTH;
    const totalHeight = TOP_MARGIN + LIFELINE_HEIGHT + 60;

    let svg = `<svg viewBox="0 0 ${totalWidth} ${totalHeight}" class="mermaid-svg" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Mermaid sequence diagram">`;
    svg += '<defs>';
    svg += '<marker id="seq-arrow" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto"><path d="M0 0 L8 3 L0 6 Z" fill="#60cdff"/></marker>';
    svg += '</defs>';

    // Draw participants
    participantArray.forEach((p, idx) => {
      const x = LEFT_MARGIN + idx * H_SPACING;
      const boxY = 10;
      
      // Participant box
      svg += `<rect x="${x}" y="${boxY}" width="${PARTICIPANT_WIDTH}" height="${PARTICIPANT_HEIGHT}" rx="6" ry="6" fill="rgba(28,28,28,0.95)" stroke="#60cdff" stroke-width="2"/>`;
      svg += `<text x="${x + PARTICIPANT_WIDTH / 2}" y="${boxY + PARTICIPANT_HEIGHT / 2 + 5}" text-anchor="middle" dominant-baseline="middle" font-size="13" fill="#ffffff" font-family="Segoe UI Variable, sans-serif" font-weight="600">${escapeHtml(p.alias)}</text>`;
      
      // Lifeline
      const lineX = x + PARTICIPANT_WIDTH / 2;
      svg += `<line x1="${lineX}" y1="${TOP_MARGIN}" x2="${lineX}" y2="${TOP_MARGIN + LIFELINE_HEIGHT}" stroke="#60cdff" stroke-width="1" stroke-dasharray="4,4"/>`;
      
      // Activation boxes will be drawn with messages
      p._x = lineX;
      p._boxX = x;
    });

    // Draw messages
    messages.forEach((msg, idx) => {
      const fromP = participants.get(msg.from);
      const toP = participants.get(msg.to);
      if (!fromP || !toP) return;

      const y = TOP_MARGIN + idx * V_SPACING + 40;
      const fromX = fromP._x;
      const toX = toP._x;
      
      const isSelf = fromP === toP;
      const isRight = toX > fromX;
      
      let pathData = '';
      let arrowX = 0;
      
      if (isSelf) {
        // Self message - loop back
        const loopX = fromX + 60;
        pathData = `M${fromX} ${y} L${loopX} ${y} L${loopX} ${y + 30} L${fromX} ${y + 30}`;
        arrowX = loopX;
      } else {
        pathData = `M${fromX} ${y} L${toX} ${y}`;
        arrowX = toX;
      }

      const stroke = msg.type === 'dashed' ? 'stroke-dasharray="4,4"' : '';
      const marker = msg.type === 'cross' ? '' : 'marker-end="url(#seq-arrow)"';
      const lineColor = msg.type === 'cross' ? '#f14c4c' : '#60cdff';
      
      svg += `<path d="${pathData}" stroke="${lineColor}" stroke-width="2" fill="none" ${stroke} ${marker}/>`;
      
      // Cross marker for async/cross
      if (msg.type === 'cross') {
        const midX = (fromX + toX) / 2;
        svg += `<line x1="${midX - 5}" y1="${y - 5}" x2="${midX + 5}" y2="${y + 5}" stroke="#f14c4c" stroke-width="2"/>`;
        svg += `<line x1="${midX - 5}" y1="${y + 5}" x2="${midX + 5}" y2="${y - 5}" stroke="#f14c4c" stroke-width="2"/>`;
      }
      
      // Message label
      const labelX = (fromX + toX) / 2;
      svg += `<text x="${labelX}" y="${y - 8}" text-anchor="middle" font-size="11" fill="#c8c8c8" font-family="Segoe UI Variable, sans-serif" paint-order="stroke" stroke="#1c1c1c" stroke-width="3">${msg.label}</text>`;
    });

    svg += '</svg>';
    return svg;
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
        const lang = fenceMatch[1].toLowerCase();
        const codeLines = [];
        i++; // Skip opening fence
        while (i < lines.length && !lines[i].match(/^```$/)) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // Skip closing fence
        const code = codeLines.join('\n');
        
        // Check for mermaid
        if (lang === 'mermaid') {
          output.push(renderMermaidDiagram(code));
        } else {
          const escapedCode = escapeHtml(code);
          output.push(renderCodeBlock(fenceMatch[1], escapedCode));
        }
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