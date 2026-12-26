# roblox-apk-mirror

Mirror of the **official, unmodified** Roblox Android package (`com.roblox.client`)
for clients that cannot reach APKPure / Google Play (e.g. mainland China).

A GitHub Actions workflow runs outside the GFW once a day, downloads the newest
package from APKPure, verifies it, and republishes the *same bytes* as GitHub
Release assets. Nothing is re-signed, repackaged, patched or merged: the asset is
byte-identical to the upstream file and keeps Roblox Corporation's original APK
signature.

## What it produces

* A GitHub Release tagged with the Roblox `versionName`, containing:
  * `roblox.apk` (universal APK) **or** `roblox.xapk` (split bundle, published as-is),
  * one extra `roblox-<abi>.xapk` per additional ABI variant (since 2.750.2046 APKPure
    ships separate `arm64-v8a` and `armeabi-v7a` bundles),
  * `latest.json`.
* `latest.json` is also committed at the repository root.

```json
{"schema":1,"package":"com.roblox.client","versionName":"2.750.2046","versionCode":25104,"type":"xapk","asset":"roblox.xapk","size":154656406,"sha256":"90bcf0ed06b9bc92d9878e5ddb59dae94f021d390db656bcd17f36c74a5c0e4f","certSha256":"2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a","publishedAt":"2026-12-26T12:54:37Z","source":"apkpure","variants":[{"abi":"arm64-v8a","type":"xapk","asset":"roblox.xapk","size":154656406,"sha256":"90bcf0ed06b9bc92d9878e5ddb59dae94f021d390db656bcd17f36c74a5c0e4f"},{"abi":"armeabi-v7a","type":"xapk","asset":"roblox-armeabi-v7a.xapk","size":147269748,"sha256":"3268a47b72c511f5a06ab868e045f6a37c6d4956d6e3cf8dade4e5edfa59386e"}]}
```

Top-level `asset` / `size` / `sha256` describe the **primary** build (best for most
devices: universal APK, else `arm64-v8a`). `variants` lists every build, so a client can
pick by device ABI: `arm64-v8a` on 64-bit phones, `armeabi-v7a` on 32-bit phones.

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
44932ea35a17a267372d71b54d1a0cb3da0dca5113e94406ae2fe18090ba1477  CN=Matt Critelli, O=Roblox Corporation (v2 / v3.0, Android 8-12)
2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a  CN=Roblox Corporation (v3.1, Android 13+)
```

`certSha256` in `latest.json` is the v3.1 signer (`2bebd189…`) on current builds;
both fingerprints are legitimate Roblox certificates.

* After publishing, the workflow re-reads the release through the API and asserts
  that every asset's size and GitHub-computed `digest` equal the values in
  `latest.json`. Each staged file is copied to its final name and re-hashed before
  the manifest is written, so the manifest and the uploaded bytes cannot disagree.

### 2026-12-26 fix: manifest/asset mismatch

Before this fix, candidates were staged as `dist/roblox.<kind>`, and a later candidate
with a lower score could overwrite the bytes while the manifest still described the
first candidate. On the first XAPK release this published `roblox.xapk` 147,269,748 B
while `latest.json` said 154,656,406 B. Accepted candidates now get unique paths, only
the chosen ones are copied to their final names, digests are re-derived from the copies,
and the post-publish check fails the run on any disagreement.

## Downloading from mainland China (measured 2026-12-26)

The stable URL the client should use is

```
https://github.com/cloudx-m/roblox-apk-mirror/releases/latest/download/<asset>
```

Single-connection 2 MB range from a mainland-China line, using a **browser User-Agent**
(Cloudflare-fronted proxies reject non-browser agents with 403/challenge):

| route (`<prefix>` + `https://github.com/…`) | result |
|---|---|
| `https://ghproxy.monkeyray.net/` | 206, **~300 KB/s** single, ~1.3 MB/s with 12 connections; answers **429** under sustained load — cool down and switch |
| `https://ghproxy.imciel.com/` | 206, ~159 KB/s (403 with a non-browser UA) |
| `https://gh.h233.eu.org/` | 206, ~73–127 KB/s (Cloudflare; 403/challenge without browser UA) |
| direct `https://github.com/…` | intermittent (timeouts / resets), ~20–45 KB/s when it works |
| `https://ghproxy.net/` | 206, ~5–10 KB/s — last resort |
| `https://gh-proxy.org/`, `https://gh-proxy.com/` | manifest works, large ranged transfers stall |
| `https://ghfast.top/`, `https://gh.llkk.cc/`, `https://ghproxy.cfd/` | unreachable or HTML, not a proxy |

The client should send `User-Agent: Mozilla/5.0 …` (it does), try routes in the order above,
treat 429/403 as "route throttled" (skip it for a while, fall back to the next), and use
`Range: bytes=…` chunks. The asset id in the API route changes whenever the release is replaced,
so fetch `https://api.github.com/repos/cloudx-m/roblox-apk-mirror/releases/latest` first.
No token is needed for this public repo; anonymous API calls are limited to 60 per hour.

## Maintenance notes

* Scheduled workflows are disabled automatically by GitHub after 60 days of
  repository inactivity; the daily commit of `latest.json` keeps the repo active.
* Cron: `17 3 * * *` (03:17 UTC = 11:17 Asia/Shanghai), plus `workflow_dispatch`.
* Run it manually: `gh workflow run mirror.yml -R cloudx-m/roblox-apk-mirror`.
* No secrets are used or stored. `GITHUB_TOKEN` (built in) is the only credential.
