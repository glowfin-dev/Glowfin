// A tour note: `code` in the code font, and its [path:a-b] citations as small line-range buttons
// that open those lines.

import {
  CITATION_PATH,
  CITATION_RE,
  decodeCitationPath,
} from "../../lib/answer";

const INLINE_CODE = /`[^`\n]+`/;
const PART_RE = new RegExp(
  String.raw`(\[${CITATION_PATH}:\d+(?:-\d+)?\]|${INLINE_CODE.source})`,
);
const CITE_RE = new RegExp(`^${CITATION_RE.source}$`);

/** A note: `code` in the code font, citations as small line-range buttons (with `onCite`). */
export function NoteText({
  text,
  onCite,
}: {
  text: string;
  onCite?: (file: string, start: number, end: number) => void;
}) {
  return (
    <>
      {text.split(PART_RE).map((part, i) => {
        const cite = CITE_RE.exec(part);
        if (cite) {
          const file = decodeCitationPath(cite[1]);
          if (!onCite) return part.replace(cite[1], () => file);
          const start = Number(cite[2]);
          const end = Number(cite[3] ?? cite[2]);
          return (
            <button
              key={i}
              type="button"
              onClick={() => onCite(file, start, end)}
              title={`${file}:${start}${end !== start ? `-${end}` : ""}`}
              className="mx-0.5 inline-flex rounded-md bg-pill px-1.5 align-[1px] font-mono text-[11px] leading-[18px] text-pill-ink hover:bg-[#3a2d6b]"
            >
              {end !== start ? `L${start}-${end}` : `L${start}`}
            </button>
          );
        }
        if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) {
          return (
            <code key={i} className="font-mono text-[0.92em] text-text-primary">
              {part
                .slice(1, -1)
                .replace(CITATION_RE, (span, token: string) =>
                  span.replace(token, () => decodeCitationPath(token)),
                )}
            </code>
          );
        }
        return part;
      })}
    </>
  );
}
