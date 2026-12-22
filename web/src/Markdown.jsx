/**
 * A small markdown renderer for assistant replies.
 *
 * The model writes markdown whether or not you ask it to -- `**Total:** Rs395`,
 * bullet lists of dishes, the occasional heading -- and rendering that as plain
 * text shows the user a wall of asterisks.
 *
 * **It builds React elements, never HTML strings.** There is no
 * `dangerouslySetInnerHTML` here, so there is no path from model output to the
 * DOM parser at all. That is not caution for its own sake: this application's
 * whole argument is that untrusted text cannot reach anything that acts on it,
 * and the model's own output is untrusted text too. A sanitiser you have to
 * trust is a weaker claim than a renderer that cannot emit markup.
 *
 * Deliberately partial. Bold, italic, inline code, bullet and numbered lists,
 * headings and paragraphs cover what the model actually produces. Links,
 * images and raw HTML are not supported, which is also the point -- a reply
 * cannot render a clickable link to anywhere.
 */

const INLINE = /(\*\*[^*]+\*\*|__[^_]+__|\*[^*\n]+\*|_[^_\n]+_|`[^`\n]+`)/g;

/** Split one line into React nodes, handling bold / italic / code. */
function inline(text, keyPrefix) {
  const parts = String(text).split(INLINE).filter((p) => p !== "" && p !== undefined);

  return parts.map((part, i) => {
    const key = `${keyPrefix}-${i}`;
    if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) {
      return <strong key={key}>{part.slice(2, -2)}</strong>;
    }
    if (part.length > 4 && part.startsWith("__") && part.endsWith("__")) {
      return <strong key={key}>{part.slice(2, -2)}</strong>;
    }
    if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) {
      return (
        <code className="inline" key={key}>
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.length > 2 && part.startsWith("*") && part.endsWith("*")) {
      return <em key={key}>{part.slice(1, -1)}</em>;
    }
    if (part.length > 2 && part.startsWith("_") && part.endsWith("_")) {
      return <em key={key}>{part.slice(1, -1)}</em>;
    }
    return <span key={key}>{part}</span>;
  });
}

const BULLET = /^\s*[-*\u2022]\s+(.*)$/;
const NUMBERED = /^\s*(\d+)[.)]\s+(.*)$/;
const HEADING = /^\s*(#{1,6})\s+(.*)$/;

export default function Markdown({ text }) {
  const lines = String(text || "").split("\n");
  const blocks = [];

  let list = null; // {ordered: bool, items: string[]}
  let paragraph = [];

  const flushParagraph = () => {
    if (!paragraph.length) return;
    const key = `p-${blocks.length}`;
    blocks.push(
      <p key={key}>
        {paragraph.map((line, i) => (
          <span key={`${key}-l-${i}`}>
            {i > 0 && <br />}
            {inline(line, `${key}-${i}`)}
          </span>
        ))}
      </p>
    );
    paragraph = [];
  };

  const flushList = () => {
    if (!list) return;
    const key = `l-${blocks.length}`;
    const Tag = list.ordered ? "ol" : "ul";
    blocks.push(
      <Tag key={key}>
        {list.items.map((item, i) => (
          <li key={`${key}-${i}`}>{inline(item, `${key}-${i}`)}</li>
        ))}
      </Tag>
    );
    list = null;
  };

  for (const line of lines) {
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }

    const heading = line.match(HEADING);
    if (heading) {
      flushParagraph();
      flushList();
      blocks.push(<h4 key={`h-${blocks.length}`}>{inline(heading[2], `h${blocks.length}`)}</h4>);
      continue;
    }

    const bullet = line.match(BULLET);
    if (bullet) {
      flushParagraph();
      if (!list || list.ordered) {
        flushList();
        list = { ordered: false, items: [] };
      }
      list.items.push(bullet[1]);
      continue;
    }

    const numbered = line.match(NUMBERED);
    if (numbered) {
      flushParagraph();
      if (!list || !list.ordered) {
        flushList();
        list = { ordered: true, items: [] };
      }
      list.items.push(numbered[2]);
      continue;
    }

    flushList();
    paragraph.push(line);
  }

  flushParagraph();
  flushList();

  return <div className="md">{blocks}</div>;
}
