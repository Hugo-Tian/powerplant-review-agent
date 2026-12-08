"""Convert structured Chinese/English Markdown reports to Proposal-v6-styled HTML and A4 PDF via headless Edge."""
from __future__ import annotations

import argparse
import html
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]


def _inline(text: str) -> str:
    text = html.escape(text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", text)
    return text


def md_to_html_body(md: str) -> str:
    lines = md.splitlines()
    out: list[str] = []
    i, n = 0, len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            buf = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(html.escape(lines[i]))
                i += 1
            i += 1
            out.append(f'<pre class="code-block"><code class="lang-{html.escape(lang)}">' + "\n".join(buf) + "</code></pre>")
            continue

        # Horizontal rule
        if stripped in ("---", "***", "___"):
            out.append('<hr class="divider" />')
            i += 1
            continue

        # Headings
        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            level = len(m.group(1))
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            i += 1
            continue

        # Blockquote / callout
        if stripped.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(_inline(lines[i].strip().lstrip(">").strip()))
                i += 1
            out.append('<div class="callout">' + "<br/>".join(buf) + "</div>")
            continue

        # Table
        if "|" in stripped and i + 1 < n and re.match(r"^\|?[\s:\-|]+\|?$", lines[i + 1].strip()):
            def split_row(row: str) -> list[str]:
                r = row.strip()
                if r.startswith("|"):
                    r = r[1:]
                if r.endswith("|"):
                    r = r[:-1]
                return [c.strip() for c in r.split("|")]

            headers = split_row(lines[i])
            aligns = []
            for cell in split_row(lines[i + 1]):
                if cell.startswith(":") and cell.endswith(":"):
                    aligns.append("center")
                elif cell.endswith(":"):
                    aligns.append("right")
                else:
                    aligns.append("left")
            i += 2
            rows = []
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(split_row(lines[i]))
                i += 1
            thead = "<tr>" + "".join(
                f'<th style="text-align:{aligns[idx] if idx < len(aligns) else "left"}">{_inline(h)}</th>'
                for idx, h in enumerate(headers)
            ) + "</tr>"
            tbody_rows = []
            for row in rows:
                tds = "".join(
                    f'<td style="text-align:{aligns[idx] if idx < len(aligns) else "left"}">{_inline(c)}</td>'
                    for idx, c in enumerate(row)
                )
                tbody_rows.append(f"<tr>{tds}</tr>")
            out.append(f'<table><thead>{thead}</thead><tbody>{"".join(tbody_rows)}</tbody></table>')
            continue

        # Unordered list
        if re.match(r"^[-*]\s+", stripped):
            items = []
            while i < n and re.match(r"^[-*]\s+", lines[i].strip()):
                items.append("<li>" + _inline(re.sub(r"^[-*]\s+", "", lines[i].strip())) + "</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                items.append("<li>" + _inline(re.sub(r"^\d+\.\s+", "", lines[i].strip())) + "</li>")
                i += 1
            out.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Paragraph
        para = []
        while i < n and lines[i].strip() and not (
            lines[i].strip().startswith(("#", ">", "```", "---", "- ", "* "))
            or re.match(r"^\d+\.\s+", lines[i].strip())
            or ("|" in lines[i] and i + 1 < n and re.match(r"^\|?[\s:\-|]+\|?$", lines[i + 1].strip()))
        ):
            para.append(_inline(lines[i].strip()))
            i += 1
        out.append("<p>" + " ".join(para) + "</p>")

    return "\n".join(out)


def build_html(title: str, subtitle: str, lang_label: str, author_line: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<title>{html.escape(title)}</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 16mm 15mm 16mm 15mm;
    @bottom-left {{
      content: "{html.escape(title)}";
      font-size: 8pt;
      color: #64748b;
      font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
    }}
    @bottom-right {{
      content: counter(page) " / " counter(pages);
      font-size: 8pt;
      color: #64748b;
      font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    color: #1f2937;
    background: #ffffff;
    font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", "Helvetica Neue", Arial, sans-serif;
    font-size: 9.4pt;
    line-height: 1.56;
    print-color-adjust: exact;
    -webkit-print-color-adjust: exact;
  }}
  .top-bar {{
    height: 5px;
    background: #0f5c4d;
    border-radius: 2px;
    margin: 0 0 10px 0;
  }}
  .doc-meta-row {{
    display: flex;
    justify-content: space-between;
    font-size: 8.2pt;
    font-weight: 700;
    color: #0f5c4d;
    letter-spacing: 0.6px;
    margin-bottom: 6px;
  }}
  .doc-meta-row .lang-tag {{ color: #64748b; font-weight: 600; }}
  .hero-title {{
    font-size: 20pt;
    font-weight: 800;
    color: #111827;
    line-height: 1.22;
    margin: 0 0 6px 0;
  }}
  .hero-sub {{
    font-size: 9.8pt;
    color: #4b5563;
    margin: 0 0 8px 0;
  }}
  .hero-author {{
    font-size: 9.2pt;
    font-weight: 700;
    color: #0f5c4d;
    margin: 0 0 14px 0;
    padding-bottom: 10px;
    border-bottom: 1.5px solid #d1e3df;
  }}
  h1 {{ display: none; }}
  h2 {{
    font-size: 12.5pt;
    font-weight: 800;
    color: #111827;
    margin: 16px 0 7px 0;
    padding-left: 8px;
    border-left: 3.5px solid #0f5c4d;
    break-after: avoid;
  }}
  h3 {{
    font-size: 10.4pt;
    font-weight: 700;
    color: #0f5c4d;
    margin: 11px 0 4px 0;
    break-after: avoid;
  }}
  h4 {{
    font-size: 9.6pt;
    font-weight: 700;
    color: #1f2937;
    margin: 8px 0 3px 0;
    break-after: avoid;
  }}
  p {{
    margin: 0 0 6px 0;
    text-align: justify;
  }}
  ul, ol {{
    margin: 2px 0 8px 0;
    padding-left: 18px;
  }}
  li {{
    margin-bottom: 3px;
    text-align: justify;
  }}
  strong {{ color: #111827; }}
  code {{
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 8.4pt;
    background: #f1f5f4;
    color: #0f5c4d;
    padding: 1px 4px;
    border-radius: 3px;
  }}
  pre.code-block {{
    background: #f4f8f7;
    border: 1px solid #d7e6e2;
    border-radius: 6px;
    padding: 9px 11px;
    font-size: 8.2pt;
    line-height: 1.42;
    overflow-x: auto;
    white-space: pre-wrap;
    margin: 6px 0 10px 0;
    break-inside: avoid;
  }}
  pre.code-block code {{
    background: none;
    color: #1f2937;
    padding: 0;
  }}
  .callout {{
    background: #edf5f3;
    border-left: 3.5px solid #0f5c4d;
    border-radius: 4px;
    padding: 8px 11px;
    margin: 8px 0 10px 0;
    color: #1f2937;
    font-size: 9pt;
    break-inside: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 7px 0 11px 0;
    font-size: 8.5pt;
    line-height: 1.42;
    break-inside: avoid;
  }}
  thead th {{
    background: #0f5c4d;
    color: #ffffff;
    font-weight: 700;
    padding: 6px 7px;
    border: 1px solid #0f5c4d;
  }}
  thead th code {{
    background: rgba(255, 255, 255, 0.18);
    color: #ffffff;
  }}
  tbody td {{
    padding: 5.5px 7px;
    border: 1px solid #dce6e3;
    vertical-align: top;
  }}
  tbody tr:nth-child(even) {{
    background: #f6faf9;
  }}
  hr.divider {{
    border: none;
    border-top: 1px solid #d7e6e2;
    margin: 12px 0;
  }}
</style>
</head>
<body>
  <div class="top-bar"></div>
  <div class="doc-meta-row">
    <span>PROJECT REPORT</span>
    <span class="lang-tag">{html.escape(lang_label)}</span>
  </div>
  <div class="hero-title">{html.escape(title)}</div>
  <div class="hero-sub">{html.escape(subtitle)}</div>
  <div class="hero-author">{html.escape(author_line)}</div>
  {body_html}
</body>
</html>
"""


def find_browser() -> str:
    for p in EDGE_PATHS:
        if os.path.isfile(p):
            return p
    raise RuntimeError("Edge or Chrome executable not found")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", required=True)
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--subtitle", required=True)
    ap.add_argument("--lang-label", required=True)
    ap.add_argument("--author", required=True)
    args = ap.parse_args()

    md_text = Path(args.md).read_text(encoding="utf-8")
    body = md_to_html_body(md_text)
    full_html = build_html(args.title, args.subtitle, args.lang_label, args.author, body)

    pdf_path = Path(args.pdf).resolve()
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    html_path = pdf_path.with_suffix(".html")
    html_path.write_text(full_html, encoding="utf-8")

    browser = find_browser()
    profile_dir = Path(tempfile.gettempdir()) / f"edge-report-{random.randint(100000, 999999)}"
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--no-pdf-header-footer",
        f"--user-data-dir={profile_dir}",
        f"--print-to-pdf={pdf_path}",
        str(html_path),
    ]
    subprocess.run(cmd, check=True)
    print(f"Generated PDF: {pdf_path} ({pdf_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
