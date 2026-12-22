"""Markdown copy of a page body, built from the same HTML, for agents and other text clients."""

import re
import urllib.parse
from html.parser import HTMLParser

VOID = {"br", "img", "input", "hr", "col", "link", "meta", "source", "wbr"}
SKIP = {"svg", "form", "script", "style", "noscript", "caption", "template"}
SKIP_CLASSES = {"copy", "sr-only", "crumbs", "bench-nav", "bar", "wallet-qr", "chart-key", "legend", "mx-legend"}
BLOCKS = {"p", "div", "section", "article", "figure", "figcaption", "ul", "ol", "dl", "nav", "details", "summary", "header", "footer"}
HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


def md_path(path):
    return "/index.md" if path == "/" else path.rstrip("/") + ".md"


class Node:
    def __init__(self, tag, attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.kids = []

    @property
    def classes(self):
        return set((self.attrs.get("class") or "").split())


class Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].kids.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].kids.append(Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].kids.append(data)


def skipped(node):
    return node.tag in SKIP or bool(node.classes & SKIP_CLASSES) or node.attrs.get("role") == "tablist"


def raw_text(node):
    return node if isinstance(node, str) else "".join(raw_text(k) for k in node.kids)


def squeeze(text):
    return re.sub(r"\s+([,.;:)])", r"\1", re.sub(r"\s+", " ", text)).strip()


class Writer:
    def __init__(self, base):
        self.base = base

    def link(self, href):
        if not href or href.startswith("#"):
            return None
        return urllib.parse.urljoin(self.base + "/", href)

    def inline(self, node):
        if isinstance(node, str):
            return node
        if skipped(node):
            return ""
        if node.tag == "br":
            return " "
        if node.tag == "img":
            return node.attrs.get("alt") or ""
        text = "".join(self.inline(k) for k in node.kids)
        if node.tag == "code":
            plain = squeeze(raw_text(node))
            return f"`{plain}`" if plain else ""
        if node.tag in ("b", "strong"):
            plain = squeeze(text)
            return f"**{plain}**" if plain and "**" not in plain else text
        if node.tag == "a":
            plain, href = squeeze(text), self.link(node.attrs.get("href"))
            return f"[{plain}]({href})" if plain and href else plain
        if node.tag == "button":
            return text
        if node.tag in BLOCKS or node.tag in ("span", "small", "li", "dt", "dd", "h3"):
            return f" {text} "
        return text

    def cell(self, node):
        kids = [k for k in node.kids if not isinstance(k, str) or k.strip()]
        if any(isinstance(k, str) for k in kids):
            return squeeze(self.inline(node))
        return "; ".join(t for t in (squeeze(self.inline(k)) for k in kids) if t)

    def table(self, node):
        rows = []

        def walk(n):
            for k in n.kids:
                if isinstance(k, str) or skipped(k):
                    continue
                if k.tag == "tr":
                    cells = [c for c in k.kids if not isinstance(c, str) and c.tag in ("th", "td")]
                    rows.append([self.cell(c).replace("|", "\\|") for c in cells])
                else:
                    walk(k)

        walk(node)
        rows = [r for r in rows if r]
        if not rows:
            return []
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        lines = [f"| {' | '.join(rows[0])} |", f"|{'---|' * width}"] + [f"| {' | '.join(r)} |" for r in rows[1:]]
        return ["\n".join(lines)]

    def pairs(self, node):
        out, label = [], ""

        def walk(n):
            nonlocal label
            for k in n.kids:
                if isinstance(k, str):
                    continue
                if k.tag == "dt":
                    label = squeeze(self.inline(k))
                elif k.tag == "dd":
                    out.append(f"- {label}: {squeeze(self.inline(k))}")
                else:
                    walk(k)

        walk(node)
        return ["\n".join(out)] if out else []

    def blocks(self, node):
        out, run = [], []

        def flush():
            text = squeeze("".join(run))
            run.clear()
            if text:
                out.append(text)

        for k in node.kids:
            if isinstance(k, str):
                run.append(k)
                continue
            if skipped(k):
                continue
            made = None
            if k.tag in HEADINGS:
                text = squeeze(self.inline(k))
                made = [f"{'#' * HEADINGS[k.tag]} {text}"] if text else []
            elif k.tag == "table":
                made = self.table(k)
            elif k.tag == "pre":
                made = [f"```\n{raw_text(k).strip()}\n```"]
            elif k.tag in ("ul", "ol"):
                items = [squeeze(self.inline(li)) for li in k.kids if not isinstance(li, str) and li.tag == "li" and not skipped(li)]
                marks = [f"{i + 1}." if k.tag == "ol" else "-" for i in range(len(items))]
                made = ["\n".join(f"{m} {t}" for m, t in zip(marks, items) if t)] if any(items) else []
            elif k.tag == "dl":
                made = self.pairs(k)
            elif k.tag == "p":
                text = squeeze(self.inline(k))
                made = [text] if text else []
            elif k.tag == "a" and any(not isinstance(x, str) and x.tag in BLOCKS for x in k.kids):
                parts = [squeeze(self.inline(x)) for x in k.kids]
                text, href = ": ".join(p for p in parts if p), self.link(k.attrs.get("href"))
                made = [f"- [{text}]({href})" if href else f"- {text}"]
            elif k.tag in BLOCKS:
                made = self.blocks(k)
            if made is None:
                run.append(self.inline(k))
                continue
            flush()
            out.extend(made)
        flush()
        return out


def page_markdown(title, description, url, updated, body, base):
    tree = Tree()
    tree.feed(body)
    head = [f"# {title}", description, f"Source: {url}" + (f"\nData as of: {updated[:10]}" if updated else "")]
    blocks = Writer(base).blocks(tree.root)
    blocks = [("#" + b if b.startswith("#") else b) for b in blocks]
    return "\n\n".join(head + blocks) + "\n"
