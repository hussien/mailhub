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

SHA-256 at the time of vendoring:

```
2af4acf5517a511b0738b011b9a0f6775e5821d2c2cb0d70bb06671252c26f5d  squire-2.4.11.min.js (before the banner line)
e2b2eb392a362df483ef5e198d55357c566c9e201091e05d84bd60547edd2f35  purify-3.5.1.min.js
```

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
