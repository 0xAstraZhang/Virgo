"""Extract page titles and Markdown from public HTML."""

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


class _Page(HTMLParser):
    """Conservative text extraction; no script execution or external resource loading."""

    ignored = {"script", "style", "nav", "header", "footer", "noscript", "svg", "template"}
    layout_ignored = {"nav", "header", "footer"}
    blocks = {"p", "div", "section", "article", "main", "ul", "ol", "li", "blockquote", "table", "tr"}

    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url, self.parts, self.title = url, [], []
        self.skip: list[str] = []
        self.content_depth = 0
        self.in_title = self.in_pre = self.in_code = self.in_row_cell = False
        self.links: list[tuple[str, int]] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"main", "article"}:
            # Recover readable content after an unclosed layout element.
            if self.skip and all(t in self.layout_ignored for t in self.skip):
                self.skip.clear()
            if not self.skip:
                self.content_depth += 1
        if tag in self.ignored and not (tag == "header" and self.content_depth):
            self.skip.append(tag)
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "tr":
            self.in_row_cell = False
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            if self.in_row_cell:
                self.parts.append(" | ")
            self.in_row_cell = True
        elif tag in self.blocks or tag == "br":
            self.parts.append("\n" + ("- " if tag == "li" else ""))
        elif tag == "pre":
            self.in_pre = True
            self.parts.append("\n```\n")
        elif tag == "code" and not self.in_pre:
            self.in_code = True
            self.parts.append("`")
        elif tag == "a":
            try:
                href = dict(attrs).get("href")
                target = urljoin(self.url, href) if href is not None else ""
                valid = urlsplit(target).scheme in {"http", "https"}
            except ValueError:
                target, valid = "", False
            self.links.append((target if valid else "", len(self.parts)))
            if valid:
                self.parts.append("[")

    def handle_endtag(self, tag):
        if self.skip:
            if tag in self.skip:
                while self.skip.pop() != tag:
                    pass
            return
        if tag in {"main", "article"}:
            self.content_depth = max(0, self.content_depth - 1)
        if tag == "title":
            self.in_title = False
        elif tag == "tr":
            self.in_row_cell = False
            self.parts.append("\n")
        elif tag in self.blocks or tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n")
        elif tag == "pre":
            self.in_pre = False
            self.parts.append("\n```\n")
        elif tag == "code" and self.in_code:
            self.in_code = False
            self.parts.append("`")
        elif tag == "a" and self.links:
            target, start_idx = self.links.pop()
            if target:
                label = "".join(self.parts[start_idx + 1 :]).strip()
                if not label:
                    # Drop empty links like [](https://...) instead of emitting noise.
                    del self.parts[start_idx:]
                else:
                    self.parts.append("](" + target.replace("(", "%28").replace(")", "%29") + ")")

    def handle_data(self, data):
        if not self.skip:
            (self.title if self.in_title else self.parts).append(data)

    def extract(self, html):
        self.feed(html)
        self.close()
        title = " ".join("".join(self.title).split())[:1000]
        text = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", "".join(self.parts)).strip()
        return title, text
