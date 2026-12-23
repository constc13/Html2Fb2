# FB2 2.1 Format Reference

This document describes the complete structure of an FB2 (FictionBook 2.1) file. Use it when you need to understand what elements are allowed where, which attributes exist, and what the structural rules are.

## Table of Contents

1. [Overview](#overview)
2. [Root Element](#root-element)
3. [Description](#description)
4. [Body](#body)
5. [Sections](#sections)
6. [Text and Inline Elements](#text-and-inline-elements)
7. [Poetry](#poetry)
8. [Citations and Epigraphs](#citations-and-epigraphs)
9. [Tables](#tables)
10. [Links and References](#links-and-references)
11. [Binary Data](#binary-data)
12. [Common Structural Rules](#common-structural-rules)

---

## Overview

An FB2 file is a single XML document. The namespace is `http://www.gribuser.ru/xml/fictionbook/2.0` and it uses `http://www.w3.org/1999/xlink` for hyperlink attributes. Typical declaration:

```xml
<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"
             xmlns:l="http://www.w3.org/1999/xlink">
```

The `xlink` namespace prefix varies (`l:`, `xlink:`, etc.) -- code should handle any prefix.

---

## Root Element

**`<FictionBook>`** contains, in order:
1. `<stylesheet>` (0 or more) -- CSS styling, attribute `type` required
2. `<description>` (exactly 1) -- All metadata
3. `<body>` (1 or more) -- Content. First body is the main text; additional bodies hold footnotes, comments, etc.
4. `<binary>` (0 or more) -- Embedded images as base64

---

## Description

**`<description>`** contains these children in order:

### title-info (required)
Book metadata:
- `<genre>` (1+) -- Genre string, optional `match` attribute (0-100 integer)
- `<author>` (1+) -- Author info (see authorType below)
- `<book-title>` (required) -- Title text
- `<annotation>` (0-1) -- Book summary (contains `<p>`, `<poem>`, `<cite>`, `<subtitle>`, `<table>`, `<empty-line>`)
- `<keywords>` (0-1) -- Comma-separated keywords
- `<date>` (0-1) -- Human-readable text, optional `value` attribute (xs:date)
- `<coverpage>` (0-1) -- Contains `<image>` elements (inline image type)
- `<lang>` (required) -- ISO 639 language code (e.g., "en", "ru")
- `<src-lang>` (0-1) -- Source language for translations
- `<translator>` (0+) -- Translator info (authorType)
- `<sequence>` (0+) -- Book series. Attributes: `name` (required), `number` (optional integer). Can nest.

### src-title-info (optional)
Same structure as title-info, for the original book if this is a translation.

### document-info (required)
Info about this FB2 document:
- `<author>` (1+) -- Who created the FB2 file
- `<program-used>` (0-1) -- Software used
- `<date>` (required) -- Creation date
- `<src-url>` (0+) -- Source URLs
- `<src-ocr>` (0-1) -- OCR software info
- `<id>` (required) -- Unique document identifier
- `<version>` (required) -- Float version number
- `<history>` (0-1) -- Change history (annotationType)
- `<publisher>` (0-1) -- Publisher with first-name, middle-name, last-name, id

### publish-info (optional)
Paper publication info:
- `<book-name>` (0-1), `<publisher>` (0-1), `<city>` (0-1), `<year>` (0-1, gYear format), `<isbn>` (0-1), `<sequence>` (0+)

### custom-info (0+)
Arbitrary metadata. Attribute: `info-type` (required).

### output (0-2)
Sharing/generation rules. Attributes: `mode` (free|paid), `include-all` (require|allow|deny), optional `price`, `currency`.

---

## authorType

An author is either:
- **Full name**: `<first-name>` (required), `<middle-name>` (optional), `<last-name>` (required), `<nickname>` (optional), `<home-page>` (0+), `<email>` (0+), `<id>` (optional)
- **Nickname only**: `<nickname>` (required), `<home-page>` (0+), `<email>` (0+), `<id>` (optional)

---

## Body

**`<body>`** has an optional `name` attribute. The first body (usually unnamed or name="main") is the main content. Subsequent bodies typically have `name="notes"` for footnotes or `name="comments"` for comments.

Body children in order:
1. `<image>` (0-1) -- Header image
2. `<title>` (0-1) -- Body title (titleType: contains `<p>` and `<empty-line>`)
3. `<epigraph>` (0+) -- Body-level epigraphs
4. `<section>` (1+) -- Content sections

---

## Sections

**`<section>`** (sectionType) is the main content container. Children in order:

1. `<title>` (0-1) -- Section title
2. `<epigraph>` (0+) -- Section epigraphs
3. `<image>` (0-1) -- Section header image
4. `<annotation>` (0-1) -- Section annotation

Then **one of two patterns** (this is a critical rule):

**A) Nested sections:**
- `<section>` (1+) -- Child sections only, no direct text content

**B) Text content:**
- First element must be one of: `<p>`, `<poem>`, `<subtitle>`, `<cite>`, `<empty-line>`, `<table>`
- Followed by 0+ of: `<p>`, `<image>`, `<poem>`, `<subtitle>`, `<cite>`, `<empty-line>`, `<table>`

A section **cannot** mix child sections with text content. It's either subsections or paragraphs, not both.

Optional attribute: `id` (xs:ID).

---

## Text and Inline Elements

### pType (paragraphs)

`<p>` is a mixed-content element. It contains text and inline formatting:
- `<strong>` -- Bold
- `<emphasis>` -- Italic
- `<strikethrough>` -- Strikethrough
- `<sub>` -- Subscript
- `<sup>` -- Superscript
- `<code>` -- Monospace/code
- `<style>` -- Named style (has required `name` attribute)
- `<a>` -- Hyperlink (see Links section)
- `<image>` -- Inline image

All formatting elements (except `<a>`) can nest inside each other. `<a>` cannot contain another `<a>`.

Attributes: `id` (optional xs:ID), `style` (optional CSS string).

### titleType

Titles contain `<p>` and `<empty-line>` elements only. Used in sections, bodies, poems, stanzas.

### subtitle

Uses pType (same as `<p>`). Typically rendered as a centered subheading.

### empty-line

`<empty-line/>` is a self-closing element representing a visual line break. No attributes, no content.

---

## Poetry

**`<poem>`** structure:
1. `<title>` (0-1) -- Poem title
2. `<epigraph>` (0+) -- Poem epigraphs
3. `<stanza>` (1+) -- One or more stanzas:
   - `<title>` (0-1) -- Stanza title
   - `<subtitle>` (0-1) -- Stanza subtitle
   - `<v>` (1+) -- Verse lines (pType, same inline formatting as `<p>`)
4. `<text-author>` (0+) -- Author attribution (pType)
5. `<date>` (0-1) -- When poem was written

Optional attribute: `id` (xs:ID).

---

## Citations and Epigraphs

### citeType
`<cite>` contains:
- 0+ of: `<p>`, `<poem>`, `<empty-line>`, `<subtitle>`, `<table>`
- `<text-author>` (0+) at the end

Optional attribute: `id` (xs:ID).

### epigraphType
`<epigraph>` contains:
- 0+ of: `<p>`, `<poem>`, `<cite>`, `<empty-line>`
- `<text-author>` (0+) at the end

Optional attribute: `id` (xs:ID).

---

## Tables

**`<table>`** uses HTML-like structure:
- `<tr>` (1+) rows, optional `align` attribute (left|right|center)
  - `<th>` or `<td>` cells (mixed content with inline formatting)
    - Attributes: `id`, `style`, `colspan`, `rowspan`, `align` (left|right|center), `valign` (top|middle|bottom)

Table attributes: `style` (optional), `id` (optional xs:ID).

---

## Links and References

**`<a>`** (linkType) -- Hyperlinks:
- Attribute `xlink:href` (required) -- Target. Internal refs start with `#`, e.g., `#note1`
- Attribute `type` (optional) -- Typically `"note"` for footnotes
- Contains text with inline formatting (no nested `<a>`)

**Footnote pattern:**
- In main body: `<a l:href="#note1" type="note">1</a>`
- In notes body (`<body name="notes">`): `<section id="note1"><title><p>1</p></title><p>Note text...</p></section>`

**Image references:**
- `<image l:href="#image1"/>` references `<binary id="image1" content-type="image/jpeg">...</binary>`

### Reference Integrity Rules
1. All `#`-prefixed hrefs must point to an existing `id` in the document
2. Image hrefs must point to `<binary>` elements
3. Anchor hrefs must point to `<section>` elements
4. `type="note"` links should point to sections in `<body name="notes">`
5. Non-typed anchors should reference sections in the same body
6. External links (no `#` prefix) are allowed and not validated

---

## Binary Data

**`<binary>`** contains base64-encoded data (typically images).
- Attribute `id` (required, xs:ID) -- Referenced by `<image>` elements via `xlink:href="#id"`
- Attribute `content-type` (required) -- MIME type, e.g., `"image/jpeg"`, `"image/png"`

---

## Common Structural Rules

These are the rules most often violated in real FB2 files:

1. **Section content exclusivity**: A section has either nested `<section>` children OR text content (`<p>`, `<poem>`, etc.), never both.

2. **Required metadata**: `<title-info>` must have at least one `<genre>`, one `<author>`, a `<book-title>`, and a `<lang>`. `<document-info>` must have at least one `<author>`, a `<date>`, an `<id>`, and a `<version>`.

3. **Element order matters**: Children of `<description>`, `<title-info>`, `<document-info>`, `<body>`, `<section>`, `<poem>`, etc. must appear in the order specified by the schema. Reordering them causes validation errors.

4. **At least one section per body**: Every `<body>` must contain at least one `<section>`.

5. **At least one stanza per poem**: Every `<poem>` must have at least one `<stanza>`, and each `<stanza>` must have at least one `<v>`.

6. **IDs must be unique**: All `id` attributes are of type xs:ID and must be unique across the entire document.

7. **Encoding**: The XML declaration should match the actual file encoding. UTF-8 is strongly recommended.

8. **Namespace**: The FictionBook namespace `http://www.gribuser.ru/xml/fictionbook/2.0` and XLink namespace `http://www.w3.org/1999/xlink` must both be declared.
