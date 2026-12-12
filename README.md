# roblox-apk-mirror

Mirror of the **official, unmodified** Roblox Android package (`com.roblox.client`)
for clients that cannot reach APKPure / Google Play (e.g. mainland China).

A GitHub Actions workflow runs outside the GFW once a day, downloads the newest
package from APKPure, verifies it, and republishes the *same bytes* as GitHub
Release assets. Nothing is re-signed, repackaged, patched or merged: the asset is
byte-identical to the upstream file and keeps Roblox Corporation's original APK
signature.

## What it produces

* A GitHub Release tagged with the Roblox `versionName`, containing
  `roblox.apk` (universal APK) or `roblox.xapk` (split bundle, published as-is),
  and `latest.json`.
* `latest.json` is also committed at the repository root.

```json
{"schema":1,"package":"com.roblox.client","versionName":"2.749.1427","versionCode":24086,"type":"apk","asset":"roblox.apk","size":242401381,"sha256":"265e1737489b9beea0ef26194c4275df9cfbbbb4c340c551fd73573055828013","certSha256":"2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a","publishedAt":"2026-12-12T12:39:06Z","source":"apkpure"}
```

## Verification performed before publishing

* ZIP integrity of the archive (`zipfile.testzip`).
* `AndroidManifest.xml` (Android binary XML) is parsed to confirm package
  `com.roblox.client`, plus `versionName` / `versionCode`; `aapt dump badging`
  cross-checks the same values.
* The APK Signing Block (v2 / v3 / v3.1) is parsed and every signer certificate
  is reported with its SHA-256; `apksigner verify` is run as a cross-check.
* Publication is refused unless the signer is a pinned Roblox Corporation
  certificate:

```
44932ea35a17a267372d71b54d1a0cb3da0dca5113e94406ae2fe18090ba1477  CN=Matt Critelli, O=Roblox Corporation (v2 / v3.0, 32-bit devices)
2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a  CN=Roblox Corporation (v3.1, 64-bit devices)
```

`certSha256` in `latest.json` is the v3.1 signer (`2bebd189…`) on current builds;
both fingerprints are legitimate Roblox certificates.

## Downloading from mainland China (measured 2026-12-12)

`github.com` itself is blocked, but GitHub's asset CDN is not. In order of
measured throughput on a mainland connection:

| route | works | throughput |
|---|---|---|
| `https://api.github.com/repos/<repo>/releases/assets/<asset-id>` with `Accept: application/octet-stream` (302 → `release-assets.githubusercontent.com`) | yes, HTTP 206 + `Accept-Ranges` | ~24 KB/s |
| `https://gh-proxy.org/<github.com url>` | yes, small files | ~6.5 KB/s on the 242 MB asset |
| `https://gh-proxy.com/<github.com url>` | yes, small files (manifest) | stalls on the 242 MB asset |
| `https://ghfast.top/`, `https://gh.llkk.cc/`, `https://ghproxy.net/`, `https://gh.zwy.one/` | no | TCP connect timeout |
| `https://ghp.ci/`, `https://ghproxy.cc/`, `https://gh-proxy.top/`, `https://github.moeyy.xyz/`, `https://hub.gitmirror.com/` | no | DNS does not resolve |
| `https://gh.api.99988866.xyz/` | no | TLS handshake rejected |

Get the current asset id from `https://api.github.com/repos/cloudx-m/roblox-apk-mirror/releases/latest`
(the id changes whenever the release is replaced), then request the asset URL with
`Accept: application/octet-stream` and follow the redirect. No token is needed for
this public repo; anonymous API calls are limited to 60 per hour.

## Maintenance notes

* Scheduled workflows are disabled automatically by GitHub after 60 days of
  repository inactivity; the daily commit of `latest.json` keeps the repo active.
* Cron: `17 3 * * *` (03:17 UTC = 11:17 Asia/Shanghai), plus `workflow_dispatch`.
* Run it manually: `gh workflow run mirror.yml -R cloudx-m/roblox-apk-mirror`.
* No secrets are used or stored. `GITHUB_TOKEN` (built in) is the only credential.
