# Check a page in a sandboxed browser

One route opens a local site in Chrome, on the host and inside a read-only worker (#3154):

```bash
"$LU_PYTHON" -I -m lu_machinery.ops.page_browser --directory site/dist -- node check.mjs
```

It serves the built site, starts Chrome, runs the command after `--` and exits with that command's status. Use
`--port <port>` instead of `--directory` for a site you already serve on loopback, on a port from 1024 up. The
command gets two variables:

| Variable | Value |
| --- | --- |
| `LU_PAGE_BROWSER_CDP` | the DevTools address, for Playwright's `chromium.connectOverCDP` |
| `LU_PAGE_BROWSER_URL` | the site's address |

A 390 and 1440 check, run from the directory that has Playwright installed:

```js
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { chromium } from "playwright";
const shots = mkdtempSync(`${tmpdir()}/page-`);
const browser = await chromium.connectOverCDP(process.env.LU_PAGE_BROWSER_CDP);
for (const width of [390, 1440]) {
  const page = await browser.newPage({ viewport: { width, height: 900 } });
  await page.goto(process.env.LU_PAGE_BROWSER_URL);
  await page.screenshot({ path: `${shots}/${width}.png`, fullPage: true });
}
await browser.close();
console.log(shots);
```

`verify_run --area pages` uses the same browser and needs no wrapper.

Never launch Chrome yourself in a read-only worker, and never pass `--no-sandbox`. Playwright's own
`chromium.launch()` passes it by default, so connect to this browser instead.

## What holds the browser

- **Network:** its namespace has a loopback interface and nothing else. A relay brings in the one port of the site
  under test. Other local services, name lookups, UDP and the internet do not exist there.
- **Files:** Chrome, the interpreter and the system directories that every review sandbox shows, read-only, and an
  empty private home. No checkout, login, user file, `/usr/local` or host `/etc`, so a worker cannot use it to read
  what its own view hides. Fonts follow the rules in `/usr/share/fontconfig` that the host enables. A rule kept in
  `/etc` is left out, so `monospace` can differ from the host's own choice.
- **Chrome's sandbox:** complete, with its own namespaces and seccomp filter. Bubblewrap only holds the outer
  namespaces open and Chrome joins them from outside, because AppArmor takes the capabilities Chrome's sandbox needs
  from every process bubblewrap starts.
- **In a read-only worker:** the sandbox cannot create namespaces (`--disable-userns`). The worker asks its launcher's
  broker with the `page-browser` verb, which takes only `start` with a port and a deadline, or `stop`. The boundary
  receipt lists each request. A worker has one browser at a time: a new check ends the one before it, and the last ends
  with the worker.

## When it does not start

Exit code 3, or an unobserved page in `verify_run`, with one of these reasons. No browser is running then.

| Reason | Meaning |
| --- | --- |
| `browser_sandbox_unavailable` | bubblewrap or nsenter is missing, or the namespaces could not be set up |
| `browser_unavailable` | no Chrome, or Chrome ended at once: its AppArmor profile must allow user namespaces, as the packaged Google Chrome's does |
| `browser_startup_timeout` | Chrome did not answer in time |

Report the reason. There is no other route, and no host setting to change from a worker.

The daily [tool readiness check](tool-readiness.md) runs this route at both widths for each seat that needs a browser.
