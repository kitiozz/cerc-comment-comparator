import type { ParsedComment } from '../types';

const LETTER_GREETING = /^Dear\s+[^\n]+[:,][ \t]*$/im;
const LETTER_SIGNOFF = /^(?:Sincerely|Respectfully(?: submitted)?|Best regards|Yours sincerely),?[ \t]*$/im;
const LETTER_PAGE_HEADER = '(?:[A-Z][a-z]+\\s+\\d{1,2},\\s+\\d{4}[ \\t]*\\n)?Page[ \\t]+(?:\\d+|[A-Za-z]+)[ \\t]*\\n';

function parseLetter(text: string): ParsedComment[] {
  const greeting = LETTER_GREETING.exec(text);
  if (!greeting) return [];
  const afterGreeting = text.slice(greeting.index + greeting[0].length);
  const signoff = LETTER_SIGNOFF.exec(afterGreeting);
  if (!signoff) return [];

  const body = afterGreeting.slice(0, signoff.index)
    // Some PDF extractors emit a wide blank line before each page's footnotes.
    .replace(new RegExp(`^[ \\t]{20,}\\n[ \\t]*\\d+[^\\S\\n]*\\n[\\s\\S]*?^${LETTER_PAGE_HEADER}(?:[ \\t]*\\n)*`, 'gm'), '\n')
    .replace(new RegExp(`^${LETTER_PAGE_HEADER}`, 'gm'), '')
    .replace(/^[ \t]*\d{1,3}[ \t]*\n/gm, '')
    .trim();
  const paragraphs = body.split(/\n[ \t]*\n+/).map((part) => part.replace(/\s+/g, ' ').trim()).filter(Boolean);
  const sections: { title: string; paragraphs: string[] }[] = [];
  let section: (typeof sections)[number] | undefined;
  for (const paragraph of paragraphs) {
    if (/^(?:Conclusion|Summary)$/i.test(paragraph)) break;
    const words = paragraph.match(/[\p{L}]+/gu) || [];
    const heading = words.length >= 3 && words.length <= 24 && !/[.!?;]$/.test(paragraph)
      && words.filter((word) => /^\p{Lu}/u.test(word)).length / words.length >= 0.55;
    if (heading) {
      section = { title: paragraph, paragraphs: [] };
      sections.push(section);
    } else {
      section?.paragraphs.push(paragraph);
    }
  }

  const items: ParsedComment[] = [];
  for (const { title, paragraphs: contents } of sections) {
    const firstRequest = contents.findIndex((part) => /^First,/i.test(part));
    const hasSecondRequest = contents.slice(firstRequest + 1).some((part) => /^Second,/i.test(part));
    const requests: string[][] = [];
    if (firstRequest >= 0 && hasSecondRequest) {
      for (const part of contents.slice(firstRequest)) {
        if (/^(?:First|Second|Third|Fourth|Fifth|Sixth|Finally),/i.test(part)) requests.push([]);
        requests.at(-1)?.push(part);
      }
    } else if (contents.length) {
      requests.push(contents);
    }
    for (const request of requests) {
      const suggestion = request.join('\n\n');
      const body = requests.length > 1 ? suggestion : `${title}\n\n${suggestion}`;
      items.push({ number: items.length + 1, title, body, suggestion });
    }
  }
  if (items.length || !body) return items;
  return [{ number: 1, title: 'Stakeholder letter', body, suggestion: body }];
}

/**
 * Parses raw text from a stakeholder comments document into structured comment items.
 * Detects numbered items, clauses, stakeholder suggestions, and draft references.
 */
export function parseCommentsFromText(text: string): ParsedComment[] {
  if (!text || !text.trim()) return [];

  const letter = parseLetter(text.replace(/\r\n/g, '\n'));
  if (letter.length) return letter;

  const lines = text.split(/\r?\n/);
  const items: ParsedComment[] = [];
  let currentLines: string[] = [];
  let count = 1;

  const isHeaderLine = (line: string): boolean => {
    const s = line.trim();
    if (!s) return false;
    
    // Examples: "1.", "1. Contract Rate:", "Comment 1:", "Issue 2:", "Clause 4.1:", "Point 3:"
    const hasNumberedHeader =
      /^(?:comment|issue|suggestion|point|clause|submission|item)?\s*#?\s*\d+[\.:)]\s+[A-Za-z]/i.test(s) ||
      /^\d+[\.:)]\s+[A-Za-z]/.test(s) ||
      /^(?:Issue|Comment|Suggestion|Point)\s+\d+[:\s]/i.test(s);

    return hasNumberedHeader;
  };

  for (const line of lines) {
    if (isHeaderLine(line) && currentLines.join('\n').trim().length > 30) {
      const full = currentLines.join('\n').trim();
      const firstLine = full.split('\n')[0].replace(/^[\d#.:\s\-_)]+/, '').trim().slice(0, 90);
      
      const draftMatch = full.match(/(?:draft\s+(?:clause|regulation|text|rule)|proposed\s+clause)[^:]*:\s*["“]?([^"”\n]{15,250})["”]?/i);
      const suggMatch = full.match(/(?:recommend(?:ed)?|suggest(?:ed)?|propose(?:d)?|request(?:ed)?)[^.]*?\.\s*(.*)/i);

      items.push({
        number: count++,
        title: firstLine || `Comment #${count - 1}`,
        body: full,
        draft_quote: draftMatch ? draftMatch[1].trim() : undefined,
        suggestion: suggMatch ? suggMatch[0].trim() : full,
      });
      currentLines = [line];
    } else {
      currentLines.push(line);
    }
  }

  if (currentLines.join('\n').trim().length > 20) {
    const full = currentLines.join('\n').trim();
    const firstLine = full.split('\n')[0].replace(/^[\d#.:\s\-_)]+/, '').trim().slice(0, 90);
    const draftMatch = full.match(/(?:draft\s+(?:clause|regulation|text|rule)|proposed\s+clause)[^:]*:\s*["“]?([^"”\n]{15,250})["”]?/i);
    const suggMatch = full.match(/(?:recommend(?:ed)?|suggest(?:ed)?|propose(?:d)?|request(?:ed)?)[^.]*?\.\s*(.*)/i);

    items.push({
      number: count++,
      title: firstLine || `Comment #${count - 1}`,
      body: full,
      draft_quote: draftMatch ? draftMatch[1].trim() : undefined,
      suggestion: suggMatch ? suggMatch[0].trim() : full,
    });
  }

  // Fallback: If no headers detected and text is multiple paragraphs
  if (items.length <= 1 && text.length > 400) {
    const paras = text
      .split(/\n\s*\n/)
      .map((p) => p.trim())
      .filter((p) => p.length > 40);

    if (paras.length > 1) {
      return paras.map((p, idx) => ({
        number: idx + 1,
        title: p.split('\n')[0].replace(/^[\d#.:\s\-_)]+/, '').trim().slice(0, 90) || `Comment #${idx + 1}`,
        body: p,
        suggestion: p,
      }));
    }
  }

  if (items.length === 0 && text.trim().length > 0) {
    items.push({
      number: 1,
      title: text.split('\n')[0].slice(0, 80) || 'Stakeholder Submission',
      body: text.trim(),
      suggestion: text.trim(),
    });
  }

  return items;
}
