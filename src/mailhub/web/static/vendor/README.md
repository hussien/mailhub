# Vendored third-party JavaScript

Served from `/static/vendor/` (no CDN). Each file is the unmodified upstream build from
registry.npmjs.org, except that the `//# sourceMappingURL` line is removed and, for Squire, a
one-line licence banner is added at the top.

| File | Package | Version | Licence | Source |
| --- | --- | --- | --- | --- |
| `htmx-2.0.11.min.js` | htmx.org | 2.0.11 | 0BSD | npm `htmx.org` |
| `htmx-sse-2.2.4.min.js` | htmx-ext-sse | 2.2.4 | 0BSD | npm `htmx-ext-sse` |
| `alpine-3.17.6.min.js` | alpinejs | 3.17.6 | MIT | npm `alpinejs` |
| `squire-2.4.11.min.js` | squire-rte | 2.4.11 | MIT | npm `squire-rte`, `dist/squire.js` |
| `purify-3.5.1.min.js` | dompurify | 3.5.1 | Apache-2.0 (dual MPL-2.0 OR Apache-2.0; used under Apache-2.0) | npm `dompurify`, `dist/purify.min.js` |
| `pdf-5.7.284.min.mjs` | pdfjs-dist | 5.7.284 | Apache-2.0 | npm `pdfjs-dist`, `legacy/build/pdf.min.mjs` |
| `pdf.worker-5.7.284.min.mjs` | pdfjs-dist | 5.7.284 | Apache-2.0 | npm `pdfjs-dist`, `legacy/build/pdf.worker.min.mjs` |

SHA-256 at the time of vendoring:

```
2af4acf5517a511b0738b011b9a0f6775e5821d2c2cb0d70bb06671252c26f5d  squire-2.4.11.min.js (before the banner line)
e2b2eb392a362df483ef5e198d55357c566c9e201091e05d84bd60547edd2f35  purify-3.5.1.min.js
93a1c3b8106822070313c9a001623d086be33bc1f7743081eef27353f7266959  pdf-5.7.284.min.mjs
cd10f3bdfa9bb5eb7632776675385f5948f4b09afe6b8b563b6199aa99d5da52  pdf.worker-5.7.284.min.mjs
```

## PDF.js for attachment previews

The attachment viewer (`static/js/attachments.js`) renders PDF pages to `<canvas>` with PDF.js:
the browser's own PDF plug-in never runs the file. Only the library and its worker are vendored
(no viewer UI, no sandbox for PDF scripts, no source maps, no wasm decoders). The **legacy**
build is used because the desktop window runs Qt WebEngine, whose Chromium is older than the
modern build's target; it is unmodified, contains no `eval` or `new Function`, and is loaded as
an ES module from `'self'` (`import()`), with the worker as a module `Worker` from `'self'`
(`worker-src 'self'` in `web/security.py`). `isEvalSupported: false` is passed anyway. PDF
JavaScript, XFA and annotations' scripts are never run.

## Why Squire for the mail editor

Squire (Fastmail's own mail editor) edits a plain `contenteditable` element, produces simple
email-friendly HTML (`<div>` per line, `<b>/<i>/<u>`, lists, blockquotes), supports per-block
text direction (`setTextDirection`), alignment, colours, font size, undo/redo and paste
clean-up, and needs neither `eval` nor inline scripts, so it runs under the app CSP. It has no
UI of its own: the toolbar is ours (`static/js/editor.js`). Squire hands all pasted or loaded
HTML to a sanitizer; we use DOMPurify with our own allow-list for that, and the server
sanitizes again on every save and before sending (`domain/richtext.py`).

## Squire licence (MIT)

```
The MIT License (MIT)

Copyright © 2011–2023 by Neil Jenkins

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

DOMPurify's licence header (Apache-2.0 / MPL-2.0) is kept at the top of its file; the full
Apache-2.0 text is at https://www.apache.org/licenses/LICENSE-2.0.
