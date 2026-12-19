import katex from 'katex';
import 'katex/dist/katex.min.css';

const unescapeHtml = (s) =>
  s.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&').replace(/&quot;/g, '"').replace(/&#39;/g, "'");

const tex = (src, display) => {
  try {
    return katex.renderToString(unescapeHtml(src).trim(), { displayMode: display, throwOnError: true, strict: 'ignore' });
  } catch {
    return null; // not valid LaTeX — leave the original text untouched
  }
};

// Replaces $$…$$ and $…$ in an HTML string with KaTeX markup. Leaves <pre>/<code>
// blocks alone, and skips prices ("$5 and $10"). Accepts $x$ and padded $ x $.
const MATH = /\$\$([\s\S]+?)\$\$|\$[ \t]+((?:\\.|[^$\\\n])+?)[ \t]+\$|\$(?!\s)((?:\\.|[^$\\\n])+?)(?<![\s\\])\$(?!\d)/g;

export function renderMath(html) {
  if (!html || html.indexOf('$') === -1) return html;
  return html
    .split(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>)/i)
    .map((part, i) => {
      if (i % 2 === 1) return part; // code block
      return part.replace(MATH, (m, block, padded, inline) => {
        const out = block !== undefined ? tex(block, true) : tex(padded ?? inline, false);
        return out ?? m;
      });
    })
    .join('');
}
