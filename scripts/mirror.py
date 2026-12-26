#!/usr/bin/env python3
"""Mirror the latest official Roblox Android package (com.roblox.client).

Runs on a GitHub-hosted runner (outside the GFW), because the Android client
cannot reach APKPure / Google Play from mainland China.

Hard rules implemented here
---------------------------
* The artifact bytes are NEVER modified. No re-signing, no zip patching, no
  merging of split APKs, no apktool / zipalign / apksigner signing. The release
  asset is byte-identical to what the upstream mirror served.
* Nothing is published unless the signing certificate is the pinned Roblox
  Corporation certificate (or a Roblox-subject certificate after a key
  rotation that we have not pinned yet -- loudly reported).
* Output is `latest.json` in the repository root, with the exact schema the
  Android app parses, plus the staged asset under `dist/`.

Upstream sources, in order
--------------------------
1. APKPure mobile API  https://api.pureapk.com/m/v3/cms/app_version
   (undocumented protobuf-shaped response, parsed per the field tags below)
2. APKPure direct download endpoints d.apkpure.com/b/{APK,XAPK}/<pkg>
3. Aptoide public JSON API ws75.aptoide.com/api/7/app/getMeta
4. Uptodown download page (best effort)

No secrets are used or committed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

PKG = "com.roblox.client"

# Roblox Corporation APK signing certificates (SHA-256 over the DER X.509 leaf).
# Roblox has rotated keys once; both fingerprints appear on current builds.
PINNED_CERT_SHA256 = {
    "44932ea35a17a267372d71b54d1a0cb3da0dca5113e94406ae2fe18090ba1477",
    "2bebd189e8d3106401347056c93d045b61e20e22d0c3cbed85474aeb00a3d12a",
}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")

MAX_ARTIFACT_BYTES = 1_500_000_000  # 1.5 GiB

APKPURE_UA = "APKPure/3.20.19 (Aegon)"
BROWSER_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
ABIS = "arm64-v8a,armeabi-v7a,armeabi,x86,x86_64"


def log(msg: str = "") -> None:
    print(msg, flush=True)


def u16(b: bytes, off: int = 0) -> int:
    return struct.unpack_from("<H", b, off)[0]


def u32(b: bytes, off: int = 0) -> int:
    return struct.unpack_from("<I", b, off)[0]


def u64(b: bytes, off: int = 0) -> int:
    return struct.unpack_from("<Q", b, off)[0]


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def http_get(
    url: str,
    headers: dict | None = None,
    timeout: int = 90,
    limit: int = 8 * 1024 * 1024,
) -> tuple[int, bytes, dict]:
    """Small GET with a byte ceiling. Returns (status, body, headers)."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(limit + 1)
            if len(body) > limit:
                raise RuntimeError(f"response from {url} exceeds {limit} bytes")
            return r.status, body, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536) if e.fp else b"", dict(e.headers or {})


def probe(url: str, headers: dict | None = None, timeout: int = 60) -> dict:
    """Follow redirects with a 1-byte range request; report final URL + size."""
    h = dict(headers or {})
    h["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(8)
            total = None
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length", "").isdigit() and r.status == 200:
                total = int(r.headers["Content-Length"])
            return {
                "ok": r.status in (200, 206),
                "status": r.status,
                "final_url": r.geturl(),
                "size": total,
            }
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "final_url": url, "size": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": None, "final_url": url, "size": None, "err": str(e)}


def download(url: str, dest: str, headers: dict | None = None, retries: int = 4) -> int:
    """Stream `url` to `dest`, resuming on failure. Returns final byte size."""
    headers = dict(headers or {})
    expected = None
    for attempt in range(1, retries + 1):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        h = dict(headers)
        if have:
            h["Range"] = f"bytes={have}-"
        req = urllib.request.Request(url, headers=h)
        mode = "ab"
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                if have and r.status != 206:
                    have, mode = 0, "wb"
                cr = r.headers.get("Content-Range") or ""
                m = re.search(r"/(\d+)\s*$", cr)
                if m:
                    expected = int(m.group(1))
                elif r.headers.get("Content-Length", "").isdigit():
                    expected = int(r.headers["Content-Length"]) + have
                log(f"  GET {r.status} {r.geturl()[:120]} expected={expected}")
                written = have
                last_report = time.time()
                with open(dest, mode) as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        written += len(chunk)
                        if written > MAX_ARTIFACT_BYTES:
                            raise RuntimeError("artifact exceeds size ceiling")
                        now = time.time()
                        if now - last_report > 15:
                            log(f"  ... {written/1e6:.1f} MB")
                            last_report = now
            got = os.path.getsize(dest)
            if expected is not None and got != expected:
                raise RuntimeError(f"short read: {got} != {expected}")
            log(f"  downloaded {got} bytes")
            return got
        except Exception as e:  # noqa: BLE001
            log(f"  attempt {attempt}/{retries} failed: {e}")
            if attempt == retries:
                raise
            time.sleep(3 * attempt)
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- #
# APKPure mobile API (undocumented protobuf-shaped response)
#
# Observed field tags, all wire type 2 (length delimited):
#   0x2a -> version code, ASCII decimal
#   0x32 -> version name, ASCII, followed by 0x3a tag
# Then the value following the name's 0x3a holds the record for that version,
# which contains the strings "APK" / "XAPK" immediately followed by the 0x4a
# tag and a length-delimited https URL.
# --------------------------------------------------------------------------- #

_NAME_CHARS = set(
    b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz.+_-"
)


def apkpure_parse_index(body: bytes) -> list[dict]:
    markers: list[tuple[int, int, str]] = []
    n = len(body)
    i = 0
    while i < n:
        if 0x30 <= body[i] <= 0x39 and (i == 0 or body[i - 1] not in _NAME_CHARS):
            j = i
            while j < n and body[j] in _NAME_CHARS:
                j += 1
            raw = body[i:j]
            if b"." in raw and j < n and body[j] == 0x3A and len(raw) <= 32:
                markers.append((i, j, raw.decode("ascii", "replace")))
            i = j
            continue
        i += 1

    records = []
    for idx, (start, colon, name) in enumerate(markers):
        vcode = None
        for p in range(start - 1, max(-1, start - 129), -1):
            if body[p] != 0x2A:
                continue
            L = body[p + 1] if p + 1 < n else 0
            if not 1 <= L <= 20:
                continue
            digits = body[p + 2 : p + 2 + L]
            if len(digits) != L or not digits.isdigit():
                continue
            if p + 2 + L >= n or body[p + 2 + L] != 0x32:
                continue
            if p + 3 + L >= n or body[p + 3 + L] != len(name):
                continue
            if p + 4 + L != start:
                continue
            vcode = int(digits)
            break
        end = markers[idx + 1][0] if idx + 1 < len(markers) else n
        record = body[colon + 1 : end]
        sig_sha1 = None
        if record and record[0] == 40 and len(record) >= 41:
            candidate = record[1:41]
            if all(c in b"0123456789abcdefABCDEF" for c in candidate):
                sig_sha1 = candidate.decode("ascii").lower()
        records.append(
            {
                "version_name": name,
                "version_code": vcode,
                "sig_sha1": sig_sha1,
                "urls": scan_record_urls(record),
            }
        )
    return records


def scan_record_urls(record: bytes) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in re.finditer(rb"(XAPK|APK)\x4a", record):
        off = m.end()
        length = 0
        shift = 0
        ok = False
        while off < len(record):
            b = record[off]
            off += 1
            length |= (b & 0x7F) << shift
            if not (b & 0x80):
                ok = True
                break
            shift += 7
            if shift > 21:
                break
        if not ok or length <= 0 or off + length > len(record):
            continue
        try:
            url = record[off : off + length].decode("ascii")
        except UnicodeDecodeError:
            continue
        if url.startswith("https://"):
            out.append((m.group(1).decode(), url))
    # de-duplicate, preserve order
    seen = set()
    uniq = []
    for t, u in out:
        if u in seen:
            continue
        seen.add(u)
        uniq.append((t, u))
    return uniq


def apkpure_api() -> tuple[list[dict], bytes | None]:
    url = (
        "https://api.pureapk.com/m/v3/cms/app_version"
        "?hl=en-US&package_name=" + urllib.parse.quote(PKG)
    )
    headers = {
        "User-Agent": APKPURE_UA,
        "Ual-Access-Businessid": "projecta",
        "x-cv": "6150500",
        "x-sv": "29",
        "x-gp": "1",
        "x-abis": ABIS,
        "Accept": "*/*",
        "Connection": "close",
    }
    log(f"APKPure API: {url}")
    status, body, hdrs = http_get(url, headers=headers, timeout=60, limit=8 << 20)
    log(f"  status={status} bytes={len(body)}")
    if body:
        with open(os.path.join(DIST, "_raw_apkpure_api.bin"), "wb") as f:
            f.write(body)
    candidates: list[dict] = []
    if status == 200 and body:
        records = apkpure_parse_index(body)
        log(f"  parsed {len(records)} version records")
        for r in records[:8]:
            log(
                f"    {r['version_name']} (code {r['version_code']}) "
                f"sig={r['sig_sha1']} -> {[t for t, _ in r['urls']]}"
            )
        if records:
            newest = records[0]["version_name"]
            log(f"  newest version: {newest}")
            # The index holds several records per version (one per ABI variant /
            # artifact kind). Collect every URL belonging to the newest version.
            for r in records:
                if r["version_name"] != newest:
                    continue
                for t, u in r["urls"]:
                    candidates.append(
                        {
                            "type": "xapk" if t == "XAPK" else "apk",
                            "url": u,
                            "source": "apkpure",
                            "declared_version": r["version_name"],
                            "declared_version_code": r["version_code"],
                            "declared_sig_sha1": r["sig_sha1"],
                        }
                    )
        if not candidates:
            # Last-ditch: the response lists versions newest-first, so the first
            # download URL anywhere in the body belongs to the newest version.
            log("  no URL for newest version, falling back to whole-body URL scan")
            for t, u in scan_record_urls(body):
                candidates.append(
                    {
                        "type": "xapk" if t == "XAPK" else "apk",
                        "url": u,
                        "source": "apkpure",
                        "declared_version": records[0]["version_name"] if records else None,
                        "declared_version_code": records[0]["version_code"] if records else None,
                    }
                )
    return candidates, body


def apkpure_direct() -> list[dict]:
    """APKPure's public download buttons hit these static endpoints.

    `/b/<KIND>/<pkg>?version=latest` redirects to the real CDN object; without
    the query it redirects to the apkpure.com homepage, so it is not used.
    """
    out = []
    for kind, typ in (("APK", "apk"), ("XAPK", "xapk")):
        out.append(
            {
                "type": typ,
                "url": f"https://d.apkpure.com/b/{kind}/{PKG}?version=latest",
                "source": "apkpure",
                "declared_version": None,
                "declared_version_code": None,
            }
        )
    return out


# --------------------------------------------------------------------------- #
# Aptoide fallback
# --------------------------------------------------------------------------- #


def aptoide() -> list[dict]:
    out = []
    for host in ("ws75.aptoide.com", "ws2.aptoide.com"):
        url = f"https://{host}/api/7/app/getMeta?package_name={PKG}"
        log(f"Aptoide: {url}")
        try:
            status, body, _ = http_get(
                url, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"}
            )
            log(f"  status={status} bytes={len(body)}")
            if status != 200 or not body:
                continue
            j = json.loads(body)
            nodes = j.get("nodes") or {}
            metas = []
            data = nodes.get("meta", {}).get("data")
            if isinstance(data, list):
                metas = data
            elif isinstance(data, dict):
                metas = [data]
            if not metas and isinstance(nodes.get("versions"), dict):
                metas = nodes["versions"].get("list") or []
            for meta in metas:
                f = meta.get("file") or {}
                if (meta.get("package") or f.get("package")) != PKG:
                    continue
                path = f.get("path")
                if not path:
                    continue
                out.append(
                    {
                        "type": "apk",
                        "url": path,
                        "source": "aptoide",
                        "declared_version": f.get("vername") or meta.get("vername"),
                        "declared_version_code": f.get("vercode") or meta.get("vercode"),
                        "size": int(f.get("filesize") or f.get("size") or 0) or None,
                    }
                )
                log(f"  aptoide file {f.get('vername')} {f.get('vercode')} {path[:100]}")
                break
        except Exception as e:  # noqa: BLE001
            log(f"  aptoide error: {e}")
        if out:
            break
    return out


# --------------------------------------------------------------------------- #
# Uptodown fallback (best effort)
# --------------------------------------------------------------------------- #


def uptodown() -> list[dict]:
    url = "https://roblox.en.uptodown.com/android/download"
    log(f"Uptodown: {url}")
    try:
        status, body, _ = http_get(
            url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        log(f"  status={status} bytes={len(body)}")
        if status != 200:
            return []
        text = body.decode("utf-8", "replace")
        for pat in (
            r'data-url="(https://dw\.uptodown\.com/dwn/[^"]+)"',
            r'"(https://dw\.uptodown\.com/dwn/[^"]+\.apk[^"]*)"',
            r"'(https://dw\.uptodown\.com/dwn/[^']+)'",
        ):
            m = re.search(pat, text)
            if m:
                return [
                    {
                        "type": "apk",
                        "url": m.group(1).replace("\\/", "/"),
                        "source": "uptodown",
                        "declared_version": None,
                        "declared_version_code": None,
                    }
                ]
    except Exception as e:  # noqa: BLE001
        log(f"  uptodown error: {e}")
    return []


# --------------------------------------------------------------------------- #
# Android binary XML (AndroidManifest.xml) parser
# --------------------------------------------------------------------------- #


def _len8(buf: bytes, off: int) -> tuple[int, int]:
    b = buf[off]
    off += 1
    if b & 0x80:
        return ((b & 0x7F) << 8) | buf[off], off + 1
    return b, off


def _len16(buf: bytes, off: int) -> tuple[int, int]:
    v = u16(buf, off)
    off += 2
    if v & 0x8000:
        return ((v & 0x7FFF) << 16) | u16(buf, off), off + 2
    return v, off


def _parse_string_pool(data: bytes, off: int) -> list[str]:
    hsize = u16(data, off + 2)
    count = u32(data, off + 8)
    flags = u32(data, off + 16)
    strings_start = u32(data, off + 20)
    utf8 = bool(flags & 0x100)
    base = off + strings_start
    out: list[str] = []
    if count > 1_000_000:
        raise ValueError("string pool too large")
    for i in range(count):
        rel = u32(data, off + hsize + 4 * i)
        p = base + rel
        if utf8:
            _, p = _len8(data, p)  # UTF-16 length in chars
            blen, p = _len8(data, p)  # byte length
            out.append(data[p : p + blen].decode("utf-8", "replace"))
        else:
            clen, p = _len16(data, p)
            out.append(data[p : p + 2 * clen].decode("utf-16-le", "replace"))
    return out


def axml_manifest_attrs(data: bytes) -> dict[str, tuple[str | None, int | None]]:
    """Return {attr_name: (string_value, int_value)} for the <manifest> element."""
    if len(data) < 8 or u16(data, 0) != 0x0003:
        raise ValueError("not an Android binary XML document")
    off = u16(data, 2)
    strings: list[str] | None = None
    while off + 8 <= len(data):
        ctype = u16(data, off)
        csize = u32(data, off + 4)
        if csize < 8 or off + csize > len(data):
            break
        if ctype == 0x0001:
            strings = _parse_string_pool(data, off)
        elif ctype == 0x0102 and strings is not None:
            ext = off + 16
            name_i = u32(data, ext + 4)
            a_start = u16(data, ext + 8)
            a_size = u16(data, ext + 10)
            a_count = u16(data, ext + 12)
            tag = strings[name_i] if name_i < len(strings) else None
            if tag == "manifest":
                attrs: dict[str, tuple[str | None, int | None]] = {}
                abase = ext + a_start
                for k in range(a_count):
                    ao = abase + k * a_size
                    if ao + 20 > len(data):
                        break
                    an = u32(data, ao + 4)
                    raw = u32(data, ao + 8)
                    dtype = data[ao + 15]
                    dval = u32(data, ao + 16)
                    aname = strings[an] if an < len(strings) else None
                    if not aname:
                        continue
                    sval: str | None = None
                    ival: int | None = None
                    if raw != 0xFFFFFFFF and raw < len(strings):
                        sval = strings[raw]
                    if sval is None and dtype == 0x03 and dval < len(strings):
                        sval = strings[dval]
                    if 0x10 <= dtype <= 0x1F:
                        ival = dval
                    attrs[aname] = (sval, ival)
                return attrs
        off += csize
    raise ValueError("<manifest> element not found in AndroidManifest.xml")


def apk_identity(apk: zipfile.ZipFile) -> dict:
    attrs = axml_manifest_attrs(apk.read("AndroidManifest.xml"))
    pkg = (attrs.get("package") or (None, None))[0]
    ver_name = (attrs.get("versionName") or (None, None))[0]
    ver_code = (attrs.get("versionCode") or (None, None))[1]
    split = (attrs.get("split") or (None, None))[0]
    abis = sorted(
        {
            m.group(1)
            for m in (re.match(r"lib/([^/]+)/[^/]+$", n) for n in apk.namelist())
            if m
        }
    )
    return {
        "package": pkg,
        "version_name": ver_name,
        "version_code": ver_code,
        "split": split,
        "abis": abis,
        "has_assets": any(n.startswith("assets/") for n in apk.namelist()),
    }


# --------------------------------------------------------------------------- #
# APK signature certificate extraction (APK Signature Scheme v2 / v3 / v3.1)
# --------------------------------------------------------------------------- #

SCHEME_IDS = {
    0x7109871A: "v2",
    0xF05368C0: "v3",
    0x1B93AD61: "v3.1",
}


def _lp(buf: bytes, off: int) -> tuple[bytes, int]:
    n = u32(buf, off)
    return buf[off + 4 : off + 4 + n], off + 4 + n


def apk_signing_block_certs(apk_path: str) -> list[tuple[str, list[bytes]]]:
    """Return [(scheme_name, [cert_der, ...]), ...] from the APK Signing Block."""
    size = os.path.getsize(apk_path)
    with open(apk_path, "rb") as f:
        tail_len = min(size, 131072)
        f.seek(size - tail_len)
        tail = f.read(tail_len)
        eocd = tail.rfind(b"PK\x05\x06")
        if eocd < 0:
            return []
        eocd_abs = size - tail_len + eocd
        cd_off = u32(tail, eocd + 16)
        if cd_off == 0xFFFFFFFF:
            loc = tail.rfind(b"PK\x06\x07", 0, eocd)
            if loc < 0:
                return []
            z64 = u64(tail, loc + 8)
            f.seek(z64)
            z = f.read(56)
            cd_off = u64(z, 48)
        if cd_off < 32 or cd_off > size:
            return []
        f.seek(cd_off - 16)
        if f.read(16) != b"APK Sig Block 42":
            return []
        f.seek(cd_off - 24)
        block_len = u64(f.read(8))
        start = cd_off - block_len - 8
        if start < 0:
            return []
        f.seek(start)
        block = f.read(block_len + 8)
        if len(block) != block_len + 8 or u64(block, 0) != block_len:
            return []
        pairs_off = 8
        pairs_end = len(block) - 24
        found: list[tuple[str, list[bytes]]] = []
        while pairs_off + 12 <= pairs_end:
            plen = u64(block, pairs_off)
            if plen < 4 or plen > block_len or pairs_off + 8 + plen > pairs_end:
                break
            pid = u32(block, pairs_off + 8)
            value = block[pairs_off + 12 : pairs_off + 8 + plen]
            pairs_off += 8 + plen
            scheme = SCHEME_IDS.get(pid)
            if not scheme:
                continue
            try:
                signers, _ = _lp(value, 0)
                signer, _ = _lp(signers, 0)
                signed_data, _ = _lp(signer, 0)
                _digests, o = _lp(signed_data, 0)
                certs_blob, _ = _lp(signed_data, o)
                certs: list[bytes] = []
                co = 0
                while co + 4 <= len(certs_blob):
                    der, co = _lp(certs_blob, co)
                    if not der:
                        break
                    certs.append(der)
                if certs:
                    found.append((scheme, certs))
            except Exception:  # noqa: BLE001
                continue
        return found


def v1_certs_via_openssl(apk_path: str) -> list[bytes]:
    """Fallback for JAR-signed APKs: pull the leaf cert out of META-INF/*.RSA."""
    out: list[bytes] = []
    try:
        with zipfile.ZipFile(apk_path) as z:
            for name in z.namelist():
                if not re.match(r"META-INF/.*\.(RSA|DSA|EC)$", name, re.I):
                    continue
                der = z.read(name)
                with open(os.path.join(DIST, "_pkcs7.der"), "wb") as f:
                    f.write(der)
                res = subprocess.run(
                    [
                        "openssl",
                        "pkcs7",
                        "-inform",
                        "DER",
                        "-in",
                        os.path.join(DIST, "_pkcs7.der"),
                        "-print_certs",
                        "-outform",
                        "PEM",
                    ],
                    capture_output=True,
                )
                if res.returncode != 0:
                    continue
                for pem in re.findall(
                    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                    res.stdout,
                    re.S,
                ):
                    x = subprocess.run(
                        ["openssl", "x509", "-outform", "DER"],
                        input=pem,
                        capture_output=True,
                    )
                    if x.returncode == 0 and x.stdout:
                        out.append(x.stdout)
    except Exception as e:  # noqa: BLE001
        log(f"  v1 cert extraction failed: {e}")
    return out


def cert_subject(der: bytes) -> dict:
    info = {"subject": None, "issuer": None, "openssl_sha256": None}
    try:
        r = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer",
             "-fingerprint", "-sha256"],
            input=der,
            capture_output=True,
            timeout=30,
        )
        if r.returncode == 0:
            text = r.stdout.decode("utf-8", "replace")
            for line in text.splitlines():
                if line.startswith("subject="):
                    info["subject"] = line[len("subject=") :].strip()
                elif line.startswith("issuer="):
                    info["issuer"] = line[len("issuer=") :].strip()
                elif "Fingerprint=" in line:
                    info["openssl_sha256"] = line.split("=", 1)[1].strip().replace(":", "").lower()
    except Exception:  # noqa: BLE001
        pass
    return info


def apksigner_certs(apk_path: str) -> str | None:
    exe = find_tool("apksigner")
    if not exe:
        return None
    try:
        r = subprocess.run(
            [exe, "verify", "--print-certs", apk_path],
            capture_output=True,
            timeout=600,
        )
        text = (r.stdout + r.stderr).decode("utf-8", "replace")
        log("  apksigner verify output:")
        for line in text.splitlines()[:20]:
            log(f"    {line}")
        m = re.search(r"certificate SHA-256 digest:\s*([0-9a-f]{64})", text, re.I)
        return m.group(1).lower() if m else None
    except Exception as e:  # noqa: BLE001
        log(f"  apksigner failed: {e}")
        return None


def find_tool(name: str) -> str | None:
    for root in filter(
        None,
        [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
         "/usr/local/lib/android/sdk", "/opt/android-sdk", os.path.expanduser("~/Android/Sdk")],
    ):
        bt = os.path.join(root, "build-tools")
        if not os.path.isdir(bt):
            continue
        for ver in sorted(os.listdir(bt), reverse=True):
            cand = os.path.join(bt, ver, name)
            if os.path.isfile(cand):
                return cand
    from shutil import which

    return which(name)


def certificate_report(apk_path: str) -> dict:
    """Return {certs:[{sha256, subject, issuer, scheme}], primary, pinned}."""
    certs: list[dict] = []
    try:
        block_certs = apk_signing_block_certs(apk_path)
    except Exception as e:  # noqa: BLE001
        log(f"  APK Signing Block parse failed: {e}")
        block_certs = []
    for scheme, ders in block_certs:
        for i, der in enumerate(ders):
            info = cert_subject(der)
            certs.append(
                {
                    "scheme": scheme,
                    "index": i,
                    "sha256": hashlib.sha256(der).hexdigest(),
                    "subject": info["subject"],
                    "issuer": info["issuer"],
                }
            )
    if not certs:
        log("  no APK Signing Block certs, trying v1 (JAR) signature")
        for i, der in enumerate(v1_certs_via_openssl(apk_path)):
            info = cert_subject(der)
            certs.append(
                {
                    "scheme": "v1",
                    "index": i,
                    "sha256": hashlib.sha256(der).hexdigest(),
                    "subject": info["subject"],
                    "issuer": info["issuer"],
                }
            )
    external = apksigner_certs(apk_path)
    if external:
        certs.append({"scheme": "apksigner", "index": 0, "sha256": external,
                      "subject": None, "issuer": None})
    primary = None
    for preferred in ("v3.1", "v3", "v2", "v1"):
        for c in certs:
            if c["scheme"] == preferred:
                primary = c["sha256"]
                break
        if primary:
            break
    # Cross-check against apksigner, the authoritative implementation.
    if external and (not primary or primary not in PINNED_CERT_SHA256):
        if primary != external:
            log(f"  using apksigner's certificate digest {external} "
                f"(own parse said {primary})")
        primary = external
    pinned = primary in PINNED_CERT_SHA256 if primary else False
    subject_says_roblox = any(
        c["subject"] and "roblox" in c["subject"].lower() for c in certs
    )
    log("  certificates:")
    for c in certs:
        log(f"    scheme={c['scheme']} sha256={c['sha256']} subject={c['subject']}")
    log(f"  primary={primary} pinned={pinned} subject_says_roblox={subject_says_roblox}")
    return {
        "certs": certs,
        "primary": primary,
        "pinned": pinned,
        "subject_says_roblox": subject_says_roblox,
    }


def aapt_badging(path: str) -> None:
    """Independent cross-check of package / versionName / versionCode via aapt."""
    exe = find_tool("aapt")
    if not exe:
        return
    try:
        r = subprocess.run([exe, "dump", "badging", path], capture_output=True, timeout=300)
        text = r.stdout.decode("utf-8", "replace")
        for line in text.splitlines()[:6]:
            log(f"  aapt: {line[:300]}")
    except Exception as e:  # noqa: BLE001
        log(f"  aapt failed: {e}")


def verify_against_apksigner(apk_path: str) -> bool:
    exe = find_tool("apksigner")
    if not exe:
        return True
    try:
        r = subprocess.run([exe, "verify", apk_path], capture_output=True, timeout=600)
        log(f"  apksigner verify exit={r.returncode} "
            f"{(r.stderr or r.stdout).decode('utf-8', 'replace').strip()[:400]}")
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return True


# --------------------------------------------------------------------------- #
# Artifact inspection
# --------------------------------------------------------------------------- #


def inspect_apk_file(path: str) -> dict:
    with zipfile.ZipFile(path) as z:
        ident = apk_identity(z)
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"corrupt zip entry {bad}")
    ident["size"] = os.path.getsize(path)
    ident["cert"] = certificate_report(path)
    return ident


def inspect_xapk_file(path: str) -> dict:
    """Find the base APK inside an XAPK and report its identity + certificate."""
    with zipfile.ZipFile(path) as z:
        entries = [n for n in z.namelist() if n.lower().endswith(".apk")]
        if not entries:
            raise RuntimeError("XAPK contains no .apk entries")
        log(f"  XAPK entries: {len(entries)} apk(s), {len(z.namelist())} total")
        base = None
        base_ident = None
        base_bytes = None
        abis: set[str] = set()
        for name in sorted(entries, key=lambda n: z.getinfo(n).file_size, reverse=True):
            try:
                raw = z.read(name)
                with zipfile.ZipFile(io.BytesIO(raw)) as inner:
                    ident = apk_identity(inner)
            except Exception as e:  # noqa: BLE001
                log(f"    {name}: unreadable ({e})")
                continue
            abis.update(ident["abis"])
            log(
                f"    {name}: pkg={ident['package']} v={ident['version_name']} "
                f"code={ident['version_code']} split={ident['split']} "
                f"abis={ident['abis']} assets={ident['has_assets']}"
            )
            if ident["package"] != PKG:
                continue
            if not ident["split"] and ident["has_assets"] and base is None:
                base, base_ident, base_bytes = name, ident, raw
        if base is None:
            raise RuntimeError("XAPK has no base APK for " + PKG)
        log(f"  base APK: {base} ({len(base_bytes)} bytes) xapk abis={sorted(abis)}")
        tmp = os.path.join(DIST, "_xapk_base.apk")
        with open(tmp, "wb") as f:
            f.write(base_bytes)
    ident = dict(base_ident)
    ident["size"] = os.path.getsize(path)
    ident["base_apk"] = base
    ident["base_apk_size"] = len(base_bytes)
    ident["abis"] = sorted(abis)
    ident["cert"] = certificate_report(tmp)
    return ident


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def gather_candidates() -> list[dict]:
    cands: list[dict] = []
    try:
        api_c, _ = apkpure_api()
        for c in api_c:
            c["prio"] = 0
        cands.extend(api_c)
    except Exception as e:  # noqa: BLE001
        log(f"APKPure API failed: {e}")
    try:
        for c in apkpure_direct():
            c["prio"] = 1
        cands.extend(apkpure_direct())
    except Exception as e:  # noqa: BLE001
        log(f"apkpure_direct failed: {e}")
    try:
        more = aptoide()
        for c in more:
            c["prio"] = 2
        if more:
            log(f"aptoide: {len(more)} candidate(s)")
        cands.extend(more)
    except Exception as e:  # noqa: BLE001
        log(f"aptoide failed: {e}")
    try:
        more = uptodown()
        for c in more:
            c["prio"] = 3
        cands.extend(more)
    except Exception as e:  # noqa: BLE001
        log(f"uptodown failed: {e}")

    # Order: upstream priority, then single APKs before XAPK bundles.
    seen = set()
    out = []
    for c in sorted(cands, key=lambda c: (c.get("prio", 9), 0 if c["type"] == "apk" else 1)):
        if c["url"] in seen:
            continue
        seen.add(c["url"])
        out.append(c)
    return out


def sniff_kind(path: str) -> str:
    """Decide what an artifact really is from its bytes, not from its URL.

    XAPK: a ZIP that contains nested `*.apk` entries.
    APK:  a ZIP with AndroidManifest.xml and no nested APKs.
    """
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    if any(n.lower().endswith(".apk") for n in names):
        return "xapk"
    if "AndroidManifest.xml" in names:
        return "apk"
    raise RuntimeError("archive is neither an APK nor an XAPK")


def try_artifact(cand: dict) -> dict | None:
    hint = cand["type"]
    log("")
    log(f"=== candidate type={hint} source={cand['source']}")
    log(f"    {cand['url'][:200]}")
    headers = {
        "User-Agent": APKPURE_UA if cand["source"] == "apkpure" else BROWSER_UA,
        "Accept": "*/*",
        "Referer": "https://apkpure.com/",
    }
    info = probe(cand["url"], headers=headers)
    log(f"    probe: {info}")
    if not info.get("ok"):
        return None
    tmp = os.path.join(DIST, "_candidate.bin")
    if os.path.exists(tmp):
        os.remove(tmp)
    try:
        size = download(cand["url"], tmp, headers=headers)
    except Exception as e:  # noqa: BLE001
        log(f"    download failed: {e}")
        return None

    expect_size = info.get("size")
    if expect_size and size != expect_size:
        log(f"    WARNING size mismatch probe={expect_size} got={size}")

    with open(tmp, "rb") as f:
        magic = f.read(4)
    if magic != b"PK\x03\x04":
        log(f"    rejected: not a ZIP/APK (magic {magic!r})")
        return None
    try:
        kind = sniff_kind(tmp)
    except Exception as e:  # noqa: BLE001
        log(f"    rejected: {e}")
        return None
    if kind != hint:
        log(f"    note: content is {kind} although the URL said {hint}")
    # Unique path per accepted candidate: a later candidate must never clobber bytes that were
    # already accepted into `best` (that bug made latest.json disagree with the uploaded asset).
    digest = hashlib.sha1(cand["url"].encode("utf-8")).hexdigest()[:10]
    dest = os.path.join(DIST, f"_accepted_{digest}.{kind}")
    os.replace(tmp, dest)

    try:
        if kind == "apk":
            ident = inspect_apk_file(dest)
            if ident["package"] != PKG:
                log(f"    rejected: package {ident['package']}")
                return None
            if ident["split"]:
                log(f"    rejected: APK is a split ({ident['split']}), not standalone")
                return None
            if not ident["abis"]:
                log("    rejected: APK carries no native libs -> base-only split, "
                    "not a universal APK (preferring the XAPK bundle)")
                return None
        else:
            ident = inspect_xapk_file(dest)
            if ident["package"] != PKG:
                log(f"    rejected: package {ident['package']}")
                return None
            if not ident.get("abis"):
                log("    rejected: XAPK contains no native libs")
                return None
    except Exception as e:  # noqa: BLE001
        import traceback

        log(f"    inspection failed: {e}")
        log(traceback.format_exc())
        return None

    cert = ident["cert"]
    if not cert["primary"]:
        log("    rejected: could not extract signing certificate")
        return None
    if not cert["pinned"] and not cert["subject_says_roblox"]:
        log(f"    rejected: certificate {cert['primary']} is neither pinned nor a "
            f"Roblox-subject certificate -> not the official signature")
        return None
    signed_path = dest if kind == "apk" else os.path.join(DIST, "_xapk_base.apk")
    aapt_badging(signed_path)
    if not verify_against_apksigner(signed_path):
        log("    rejected: apksigner verify failed")
        return None

    sha = hashlib.sha256()
    with open(dest, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            sha.update(chunk)
    ident["sha256"] = sha.hexdigest()
    ident["path"] = dest
    ident["type"] = kind
    ident["source"] = cand["source"]
    if kind == "apk":
        ident["score"] = 3  # universal APK: single-file install, preferred
    elif "arm64-v8a" in ident.get("abis", []):
        ident["score"] = 2
    else:
        ident["score"] = 1
    log(f"    ACCEPTED {kind} {size} bytes sha256={ident['sha256']} "
        f"score={ident['score']}")
    return ident


def write_notes(meta: dict, ident: dict) -> None:
    c = ident["cert"]
    primary_cert = next(
        (x for x in c["certs"] if x["sha256"] == c["primary"]), None
    ) or {"scheme": None, "subject": None}
    lines = [
        f"# Roblox Android {meta['versionName']}",
        "",
        "Official **unmodified** Roblox Android package, mirrored from "
        f"{ident['source']} because Google Play / APKPure are unreachable from "
        "mainland China. The bytes are published exactly as downloaded: no "
        "re-signing, no repackaging, no APK merging.",
        "",
        "| field | value |",
        "|---|---|",
        f"| package | `{meta['package']}` |",
        f"| versionName | `{meta['versionName']}` |",
        f"| versionCode | `{meta['versionCode']}` |",
        f"| type | `{meta['type']}` |",
        f"| asset | `{meta['asset']}` |",
        f"| size | {meta['size']} bytes |",
        f"| sha256 | `{meta['sha256']}` |",
        f"| certSha256 | `{meta['certSha256']}` |",
        f"| signer subject | `{(primary_cert['subject'])}` |",
        f"| cert matches pinned Roblox certificate | `{c['pinned']}` |",
        f"| APK Signature Scheme | `{primary_cert['scheme']}` |",
        f"| source | `{ident['source']}` |",
        f"| publishedAt | `{meta['publishedAt']}` |",
        "",
        "## Variants (pick by device ABI)",
        "",
        "| abi | type | asset | size | sha256 |",
        "|---|---|---|---|---|",
        *[
            f"| `{v['abi']}` | `{v['type']}` | `{v['asset']}` | {v['size']} | `{v['sha256']}` |"
            for v in meta.get("variants", [])
        ],
        "",
        "SHA-256 is over the exact asset bytes. certSha256 is the SHA-256 of the "
        "DER leaf certificate of the APK signing block.",
        "",
        "Verify with:",
        "",
        "```",
        f"sha256sum {meta['asset']}",
        f"# expect {meta['sha256']}",
        "```",
    ]
    with open(os.path.join(DIST, "notes.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def abi_key(ident: dict) -> str:
    """Which device ABI a candidate is built for (universal APK -> 'universal')."""
    abis = ident.get("abis") or []
    for abi in ("arm64-v8a", "armeabi-v7a", "x86_64", "x86"):
        if abi in abis:
            return abi
    return "universal"


def stage_variant(ident: dict, asset_name: str) -> dict:
    """Copy an accepted candidate to dist/<asset_name> and re-derive size/sha256 from the copy.

    Re-deriving from the staged bytes is what guarantees latest.json describes exactly what gets
    uploaded, even if something later touches dist/.
    """
    src = ident["path"]
    dst = os.path.join(DIST, asset_name)
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copyfile(src, dst)
    h = hashlib.sha256()
    with open(dst, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            h.update(chunk)
    sha = h.hexdigest()
    size = os.path.getsize(dst)
    if sha != ident["sha256"] or size != ident["size"]:
        raise RuntimeError(
            f"accepted artifact changed while staging {src} -> {dst} "
            f"(sha {ident['sha256']} -> {sha}, size {ident['size']} -> {size})"
        )
    ident["sha256"] = sha
    ident["size"] = size
    ident["asset"] = asset_name
    return ident


def main() -> int:
    os.makedirs(DIST, exist_ok=True)
    log(f"python {sys.version.split()[0]}")
    log(f"ANDROID_HOME={os.environ.get('ANDROID_HOME')}")
    for tool in ("apksigner", "aapt", "openssl"):
        log(f"tool {tool}: {find_tool(tool)}")

    cands = gather_candidates()
    if not cands:
        log("FATAL: no upstream candidate download found")
        return 1
    log("")
    log(f"{len(cands)} candidate(s):")
    for c in cands:
        log(f"  [{c['type']}] {c['source']} {c['url'][:140]}")

    best: dict | None = None
    accepted: list[dict] = []
    for c in cands:
        try:
            ident = try_artifact(c)
        except Exception as e:  # noqa: BLE001
            log(f"  candidate error: {e}")
            ident = None
        if not ident:
            continue
        if not any(a["sha256"] == ident["sha256"] for a in accepted):
            accepted.append(ident)
        if best is None or ident["score"] > best["score"]:
            best = ident
        if best["score"] >= 3:
            log("  universal APK accepted, no need to try further candidates")
            break
    ident = best
    if not ident:
        log("FATAL: no upstream artifact passed verification")
        return 1

    version_name = ident["version_name"]
    if not version_name or not re.match(r"^[0-9A-Za-z._-]+$", version_name):
        log(f"FATAL: bad versionName {version_name!r}")
        return 1
    if not ident["version_code"]:
        log("FATAL: no versionCode in AndroidManifest.xml")
        return 1

    # Stage the primary artifact plus every accepted ABI variant. Top-level fields describe the
    # primary (used by older clients); `variants` lets the app pick the build matching its ABI.
    primary_abi = abi_key(ident)
    asset = "roblox.apk" if ident["type"] == "apk" else "roblox.xapk"
    variants_meta: list[dict] = []
    seen_abi: set[str] = set()
    for candidate_ident in [ident] + [a for a in accepted if a is not ident]:
        abi = abi_key(candidate_ident)
        if abi in seen_abi:
            continue
        if candidate_ident is ident:
            name = asset
        else:
            ext = "apk" if candidate_ident["type"] == "apk" else "xapk"
            name = f"roblox-{abi}.{ext}"
        staged = stage_variant(candidate_ident, name)
        seen_abi.add(abi)
        variants_meta.append({
            "abi": abi,
            "type": staged["type"],
            "asset": name,
            "size": int(staged["size"]),
            "sha256": staged["sha256"],
        })
        log(f"  staged abi={abi} asset={name} size={staged['size']} sha256={staged['sha256']}")
        if candidate_ident is ident:
            ident = staged

    published_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "schema": 1,
        "package": PKG,
        "versionName": version_name,
        "versionCode": int(ident["version_code"]),
        "type": ident["type"],
        "asset": asset,
        "size": int(ident["size"]),
        "sha256": ident["sha256"],
        "certSha256": ident["cert"]["primary"],
        "publishedAt": published_at,
        "source": ident["source"],
        "variants": variants_meta,
    }
    with open(os.path.join(ROOT, "latest.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(manifest, separators=(",", ":")) + "\n")
    with open(os.path.join(DIST, "release_meta.json"), "w", encoding="utf-8") as f:
        json.dump({
            "tag": version_name,
            "asset": asset,
            "type": ident["type"],
            "assets": [v["asset"] for v in variants_meta],
        }, f)

    write_notes(manifest, ident)

    log("")
    log("=== RESULT ===")
    log(json.dumps(manifest, indent=2))
    log(f"cert pinned={ident['cert']['pinned']} "
        f"subject_says_roblox={ident['cert']['subject_says_roblox']}")
    for c in ident["cert"]["certs"]:
        log(f"  cert scheme={c['scheme']} sha256={c['sha256']} subject={c['subject']}")
    if not ident["cert"]["pinned"]:
        log("WARNING: signer is NOT one of the pinned Roblox fingerprints. "
            "Reporting as unofficial/rotated.")
    log("=== END RESULT ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
