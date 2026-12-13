# Vendored dashboard assets

The dashboard serves these files from `/static/vendor/` so it loads with no
third-party network access under a `script-src 'self'; style-src 'self'`
Content-Security-Policy. `base.html` references each script and stylesheet
with an `integrity` attribute holding the digest of the vendored bytes.
`tests/test_static_assets.py` checks the files, digests and licenses offline.

| File | Version | License | Source |
|---|---|---|---|
| `bootstrap/5.3.3/bootstrap.min.css` | Bootstrap 5.3.3 | MIT (`bootstrap/5.3.3/LICENSE`) | `dist/css/bootstrap.min.css` in https://registry.npmjs.org/bootstrap/-/bootstrap-5.3.3.tgz |
| `bootstrap/5.3.3/bootstrap.bundle.min.js` | Bootstrap 5.3.3 | MIT (`bootstrap/5.3.3/LICENSE`) | `dist/js/bootstrap.bundle.min.js` in the same tarball |
| `htmx/1.9.12/htmx.min.js` | htmx 1.9.12 | 0BSD (`htmx/1.9.12/LICENSE`) | `dist/htmx.min.js` in https://registry.npmjs.org/htmx.org/-/htmx.org-1.9.12.tgz |

npm tarball integrity, as published by the registry:

- `bootstrap-5.3.3.tgz`: `sha512-8HLCdWgyoMguSO9o+aH+iuZ+aht+mzW0u3HIMzVu7Srrpv7EBBxTnrFlSCskwdY1+EOFQSm7uMJhNQHkdPcmjg==`
- `htmx.org-1.9.12.tgz`: `sha512-VZAohXyF7xPGS52IM8d1T1283y+X4D+Owf3qY1NZ9RuBypyu9l8cGsxUMAG5fEAb/DhT7rDoJ9Hpu5/HxFD3cw==`

## Digests

| File | Upstream SHA-384 (unmodified release file) | Vendored SHA-384 |
|---|---|---|
| `bootstrap.min.css` | `sha384-QWTKZyjpPEjISv5WaRU9OFeRpok6YctnYmDr5pNlyT2bRjXh0JMhjY6hW+ALEwIH` | `sha384-un12JRiVsz3H9CiaZz9ZxHWas5vq7JenmH2k1pz3DFjeU1CbbXaGNMJygfpyvg6o` |
| `bootstrap.bundle.min.js` | `sha384-YvpcrYf0tY3lHB60NNkmXc5s9fDVZLESaAA55NDzOxhy9GkcIdslK1eN7N6jIeHz` | `sha384-00cMvym/WJfVMpmxu2PeSOdfPyvcpTuIKc/XVop3ChDNDqiBdQtg/Zv9DzkRV9uh` |
| `htmx.min.js` | `sha384-ujb1lZYygJmzgSwoxRggbCHcjc0rB2XoQrxeTUQyRjrOnlCoYta87iKBWq3EsdM2` | same (unmodified) |

The upstream digests are the SRI values the dashboard used when it loaded
these files from the jsDelivr and unpkg CDNs.

## Local modification

The two Bootstrap files end in a source-map comment pointing at a `.map`
file that is not shipped. Only that final line is removed, together with the
newline before it:

- `bootstrap.min.css`: `\n/*# sourceMappingURL=bootstrap.min.css.map */`
- `bootstrap.bundle.min.js`: `\n//# sourceMappingURL=bootstrap.bundle.min.js.map`

Appending that exact trailer to the vendored file reproduces the upstream
digest; the test suite checks this. htmx is unmodified.

## Refreshing

1. Download the release tarball from the npm registry into an empty
   directory outside the repository, for example
   `curl -fsSLO https://registry.npmjs.org/htmx.org/-/htmx.org-<version>.tgz`.
2. Compare its SHA-512 with the registry's `dist.integrity`
   (`curl -fsS https://registry.npmjs.org/htmx.org/<version>`):
   `openssl dgst -sha512 -binary <file>.tgz | openssl base64 -A`.
3. Extract it, and copy the `dist/` file and `LICENSE` into a new
   `<package>/<version>/` directory here. Strip a trailing
   `sourceMappingURL` line as above if present.
4. Compute each vendored file's digest:
   `openssl dgst -sha384 -binary <file> | openssl base64 -A`.
5. Update the paths and `integrity` values in `templates/base.html`, the
   tables above, and the expected values in `tests/test_static_assets.py`.
   Delete the old version directory.
