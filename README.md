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
  `roblox.apk` (universal APK) or `roblox.xapk` (split bundle, published as-is).
* `latest.json` — release asset **and** committed at the repository root:

```json
{"schema":1,"package":"com.roblox.client","versionName":"2.749.1427","versionCode":1427,"type":"apk","asset":"roblox.apk","size":263922211,"sha256":"<hex>","certSha256":"<hex>","publishedAt":"<ISO8601 UTC>","source":"apkpure"}
```

## Verification performed before publishing

* ZIP integrity of the archive (`zipfile.testzip`).
* `AndroidManifest.xml` (binary XML) is parsed to confirm package
  `com.roblox.client`, `versionName`, `versionCode`.
* The APK Signing Block (v2 / v3 / v3.1) is parsed and every signer certificate
  is reported with its SHA-256; `apksigner verify` is run as a cross-check.
* Publication is refused unless the signer is a pinned Roblox Corporation
  certificate:

```
44932ea35a17a267372d71b54d1a0cb3da0dca5113e94406ae2fe18090ba1477
2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a
```

## Using it from China

Release assets are mirrored through a GitHub proxy, e.g.

```
https://gh-proxy.com/https://github.com/cloudx-m/roblox-apk-mirror/releases/download/<version>/latest.json
```

## Maintenance notes

* Scheduled workflows are disabled automatically by GitHub after 60 days of
  repository inactivity; the daily commit of `latest.json` keeps the repo active.
* Run it manually: `gh workflow run mirror.yml -R cloudx-m/roblox-apk-mirror`.
* No secrets are used or stored. `GITHUB_TOKEN` (built in) is the only credential.
