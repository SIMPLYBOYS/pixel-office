#!/usr/bin/env python3
"""辦公室狀態搬家：匯出成一個檔、在另一台電腦匯入。

  python tools/office_transfer.py export [--out 檔名.tar.gz] [--with-transcripts] [--with-workspace]
  python tools/office_transfer.py import 檔名.tar.gz [--dry-run] [--force]

為什麼要有（2026-12-09）：狀態散在三個地方（pixel-office、cogito workspace、家目錄底下的員工 profile），
刻意不進 git（公開 repo），而且寫死了本機路徑——光 office_state.json 就有上千處 /Users/<你>/…。
直接複製只有在新電腦的使用者名稱、目錄結構完全一樣時才會動。

做法：
- 預設只帶【核心】：團隊（人設、常駐許可、驗收意見、班表、技能提案）、狀態檔（任務卡、生活記憶）、稽核帳本、
  每人一份的記憶、員工 profile 的 settings.json、已採用的技能、cogito 的 .claw（記憶、技能）。
  對話紀錄（--with-transcripts，回溯／技能反思／接續對話要用）與員工的工作區產出（--with-workspace）可選。
- 路徑改寫成代號（{PO:HOME} 之類），匯入時換成新機器的路徑；Claude Code 拿路徑當資料夾名稱的那種編碼也一起換。
- 稽核帳本【原樣】：它是 hash 鏈，改一個字整條就斷；舊路徑本來就是歷史。匯入後驗整條鏈。
- 憑證一律不帶（.env、token、登入檔、.claude.json——它有帳號資料與 MCP 的 env）：在新機器重新登入。
- 每個檔附 sha256；匯入前全部驗過，一個不對就整包不寫。目的地已有檔案：要 --force，而且先把會被蓋掉的打包備份。
- 匯入時橋要停著：橋每兩秒存一次狀態，會把剛匯入的蓋掉。

只用標準函式庫（.env 用很小的解析器讀），在沒裝 venv 的新電腦上也能先跑起來。
"""
import argparse
import hashlib
import io
import json
import os
import re
import socket
import sys
import tarfile
import time
from pathlib import Path

FORMAT = 1
BACKEND = Path(__file__).resolve().parent.parent
TEXT_EXT = {".json", ".jsonl", ".md", ".yaml", ".yml", ".txt", ".toml"}
# 憑證與敏感設定：在哪裡都不帶
SECRET_NAMES = {".env", "token", "auth.json", ".credentials.json", ".claude.json", "credentials.json", "world.json"}
SECRET_RE = re.compile(r"\.(pem|key|p12|crt)$|^id_(rsa|ed25519)|\.bak(-\d+)?$|\.lock$|^\.DS_Store$")


def read_env(path: Path) -> dict:
    env = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
            if m and not line.lstrip().startswith("#"):
                env[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return env


def roots_from_env() -> dict:
    """這台電腦上各個根目錄在哪：跟橋同一套來源（環境變數優先，其次 backend/.env，再來預設值）。"""
    env = {**read_env(BACKEND / ".env"), **os.environ}
    home = Path(env.get("HOME") or Path.home())
    ch = env.get("COGITO_CHANNELS")
    channels = Path(ch).expanduser() if ch else None
    cfg = env.get("CLAUDE_CONFIG_DIR")
    return {
        "HOME": home,
        "PIXEL_OFFICE": BACKEND.parent,
        "TEAM": Path(env.get("OFFICE_TEAM_DIR") or BACKEND / "team").expanduser(),
        "STATE": Path(env.get("OFFICE_STATE") or BACKEND / "office_state.json").expanduser(),
        "AUDIT": Path(env.get("OFFICE_AUDIT_DIR") or BACKEND / "audit").expanduser(),
        "CHANNELS": channels,
        "WORKSPACE": channels.parent if channels else None,
        "CLAUDE_CONFIG": Path(cfg).expanduser() if cfg else None,
        "CODEX_HOME": Path(env.get("OFFICE_CODEX_HOME") or home / ".codex-office").expanduser(),
    }


def enc(p: str) -> str:
    """Claude Code 拿路徑當資料夾名稱的編碼（實測：英數以外一律換成 -）。"""
    return re.sub(r"[^A-Za-z0-9]", "-", p)


# 會出現在檔案內容裡、要換成代號的根目錄（長的先換：它們彼此巢狀）
PATH_ROOTS = ("CHANNELS", "WORKSPACE", "CLAUDE_CONFIG", "CODEX_HOME", "PIXEL_OFFICE", "HOME")


def rewrite_pairs(roots: dict) -> list[tuple[str, str]]:
    pairs = []
    for name in PATH_ROOTS:
        p = roots.get(name)
        if p is None:
            continue
        s = str(Path(p).resolve()) if Path(p).exists() else str(p)
        pairs += [(s, "{PO:%s}" % name), (enc(s), "{PO-ENC:%s}" % name)]
        if s != str(p):   # macOS 的 /var 是 /private/var 的連結：兩種寫法都換
            pairs += [(str(p), "{PO:%s}" % name), (enc(str(p)), "{PO-ENC:%s}" % name)]
    return sorted(pairs, key=lambda x: -len(x[0]))


def to_tokens(text: str, pairs) -> str:
    for real, tok in pairs:
        text = text.replace(real, tok)
    return text


def from_tokens(text: str, roots: dict) -> str:
    def sub(m):
        name, encoded = m.group(2), m.group(1) == "-ENC"
        p = roots.get(name)
        if p is None:
            raise KeyError(name)
        return enc(str(p)) if encoded else str(p)
    return re.sub(r"\{PO(-ENC)?:([A-Z_]+)\}", sub, text)


def secret(path: Path) -> bool:
    return path.name in SECRET_NAMES or bool(SECRET_RE.search(path.name))


def walk(base: Path, skip_dirs=()):
    if base is None or not base.exists():
        return
    if base.is_file():
        yield base
        return
    for dp, dns, fns in os.walk(base):
        d = Path(dp)
        # 員工工作區裡綁 repo 的 worktree（有 .git 檔）是那個 repo 的、不是辦公室的狀態；備份、快取目錄也不帶
        dns[:] = [n for n in dns if n not in skip_dirs and not (d / n / ".git").exists() and not n.startswith("memory-backup-")]
        for fn in fns:
            f = d / fn
            if f.is_file() and not f.is_symlink() and not secret(f):
                yield f


def plan_export(roots: dict, transcripts: bool, workspace: bool) -> list[tuple[str, Path, bool]]:
    """(在包裡的名字, 這台電腦上的檔, 要不要改寫路徑)。包裡的名字開頭是根目錄代號，匯入時照代號放回去。"""
    items = []

    def add(base: Path | None, root: str, rewrite=True, skip_dirs=()):
        if base is None:
            return
        for f in walk(base, skip_dirs):
            rel = f.relative_to(roots[root]).as_posix()
            items.append((f"{root}/{to_tokens(rel, rewrite_pairs(roots))}", f, rewrite and f.suffix in TEXT_EXT))
    add(roots["TEAM"], "TEAM")
    if roots["STATE"].is_file():
        items.append(("STATE/" + roots["STATE"].name, roots["STATE"], True))
    add(roots["AUDIT"], "AUDIT", rewrite=False)   # hash 鏈：一個字都不能動
    cfg = roots["CLAUDE_CONFIG"]
    if cfg is not None:
        add(cfg / "memory", "CLAUDE_CONFIG")
        if (cfg / "settings.json").is_file():
            items.append(("CLAUDE_CONFIG/settings.json", cfg / "settings.json", True))
        if transcripts:
            add(cfg / "projects", "CLAUDE_CONFIG", skip_dirs=("memory",))
    if transcripts and roots.get("CODEX_HOME") is not None:   # 狀態檔記著要接哪一條 Codex 對話：內容在這裡
        add(roots["CODEX_HOME"] / "sessions", "CODEX_HOME")
    ch = roots["CHANNELS"]
    if ch is not None:
        if workspace:
            add(ch, "CHANNELS", skip_dirs=(".git", "node_modules", "__pycache__"))
        else:   # 只帶各員工已採用的技能
            for d in sorted(ch.glob("office_*/.claude/skills")):
                add(d, "CHANNELS")
        add(roots["WORKSPACE"] / ".claw", "WORKSPACE", skip_dirs=("traces",))
    seen, out = set(), []
    for name, f, rw in items:   # 同一個檔可能從兩條路被加進來
        if name not in seen:
            seen.add(name)
            out.append((name, f, rw))
    return out


def export(out: Path, transcripts: bool, workspace: bool, roots: dict | None = None) -> dict:
    roots = roots or roots_from_env()
    pairs = rewrite_pairs(roots)
    files, total = [], 0
    with tarfile.open(out, "w:gz") as tar:
        for name, f, rw in plan_export(roots, transcripts, workspace):
            data = f.read_bytes()
            if rw:
                try:
                    data = to_tokens(data.decode("utf-8"), pairs).encode("utf-8")
                except UnicodeDecodeError:
                    pass
            info = tarfile.TarInfo("files/" + name)
            info.size, info.mtime, info.mode = len(data), int(f.stat().st_mtime), 0o600
            tar.addfile(info, io.BytesIO(data))
            files.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "rewritten": rw})
            total += len(data)
        manifest = {"format": FORMAT, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": socket.gethostname(),
                    "options": {"transcripts": transcripts, "workspace": workspace},
                    "roots_used": sorted({n.split("/", 1)[0] for n in (x["name"] for x in files)}),
                    "files": files}
        raw = json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
        info = tarfile.TarInfo("manifest.json")
        info.size, info.mtime, info.mode = len(raw), int(time.time()), 0o600
        tar.addfile(info, io.BytesIO(raw))
    os.chmod(out, 0o600)   # 裡面有人設、帳本、記憶：只給自己讀
    return {"out": str(out), "files": len(files), "bytes": total}


def audit_chain_ok(path: Path) -> tuple[bool, str]:
    """跟橋的 audit_verify 同一套：序號連續、prev 接得上、每筆 hash 對得上。"""
    prev, n = "", 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        n += 1
        try:
            d = json.loads(raw)
        except ValueError:
            return False, f"第 {n} 筆不是合法 JSON"
        body = {k: v for k, v in d.items() if k != "hash"}
        h = hashlib.sha256((d.get("prev", "") + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode("utf-8")).hexdigest()
        if d.get("seq") != n or d.get("prev", "") != prev or h != d.get("hash"):
            return False, f"第 {n} 筆對不上"
        prev = d["hash"]
    return True, f"{n} 筆"


def bridge_running(port: int = 8123) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def import_bundle(bundle: Path, dry_run: bool = False, force: bool = False, roots: dict | None = None,
                  check_bridge: bool = True) -> dict:
    roots = roots or roots_from_env()
    with tarfile.open(bundle, "r:gz") as tar:
        manifest = json.loads(tar.extractfile("manifest.json").read())
        if manifest.get("format") != FORMAT:
            raise SystemExit(f"不認得的匯出格式：{manifest.get('format')}")
        blobs = {}
        for m in manifest["files"]:
            f = tar.extractfile("files/" + m["name"])
            data = f.read() if f else b""
            if hashlib.sha256(data).hexdigest() != m["sha256"]:   # 一個不對就整包不寫
                raise SystemExit(f"校驗碼不符：{m['name']}——檔案損壞或被改過，什麼都沒寫")
            blobs[m["name"]] = (data, m["rewritten"])
    missing = [r for r in manifest["roots_used"] if r not in ("STATE",) and roots.get(r) is None]
    if "STATE" in manifest["roots_used"] and roots.get("STATE") is None:
        missing.append("STATE")
    if missing:
        raise SystemExit(f"這台電腦還沒設定：{', '.join(missing)}（看 backend/.env 的 COGITO_CHANNELS、CLAUDE_CONFIG_DIR）")
    plan = []   # (目的地, 內容)
    for name, (data, rw) in blobs.items():
        root, rel = name.split("/", 1)
        rel = from_tokens(rel, roots)
        dst = roots["STATE"] if root == "STATE" else Path(roots[root]) / rel
        if rw:
            try:
                data = from_tokens(data.decode("utf-8"), roots).encode("utf-8")
            except UnicodeDecodeError:
                pass
        plan.append((dst, data))
    clash = [dst for dst, data in plan if dst.exists() and dst.read_bytes() != data]
    report = {"files": len(plan), "overwrite": len(clash), "bytes": sum(len(x) for _, x in plan)}
    if dry_run:
        report["dry_run"] = True
        report["sample_overwrite"] = [str(d) for d in clash[:10]]
        return report
    if check_bridge and bridge_running():
        raise SystemExit("橋（8123）還在跑：它每兩秒存一次狀態，會把匯入的蓋掉。先停橋再匯入")
    if clash and not force:
        raise SystemExit(f"目的地已經有 {len(clash)} 個檔、內容不同（例：{clash[0]}）——確定要蓋過去就加 --force（會先打包備份）")
    if clash:
        bak = Path(roots["STATE"]).parent / f"pre-import-backup-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"   # 狀態檔旁邊（平常就是 backend/）
        with tarfile.open(bak, "w:gz") as tar:
            for d in clash:
                tar.add(d, arcname=str(d).lstrip("/"))
        os.chmod(bak, 0o600)
        report["backup"] = str(bak)
    for dst, data in plan:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".importing")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
    audit = roots["AUDIT"] / "ledger.jsonl"
    if audit.is_file():
        ok, why = audit_chain_ok(audit)
        report["audit"] = ("完整，" if ok else "⚠ 斷了：") + why
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="辦公室狀態搬家：匯出／匯入")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="打包成一個檔")
    e.add_argument("--out", default=f"pixel-office-export-{time.strftime('%Y%m%d-%H%M')}.tar.gz")
    e.add_argument("--with-transcripts", action="store_true", help="帶 Claude Code 的對話紀錄（回溯、技能反思、接續對話用；很大）")
    e.add_argument("--with-workspace", action="store_true", help="帶員工工作區的全部產出（日報、帳本；綁 repo 的 worktree 不帶）")
    i = sub.add_parser("import", help="在這台電腦還原")
    i.add_argument("bundle")
    i.add_argument("--dry-run", action="store_true", help="只檢查、列出會寫哪些檔，不寫")
    i.add_argument("--force", action="store_true", help="目的地已有不同內容的檔時照樣蓋（會先備份）")
    a = ap.parse_args()
    if a.cmd == "export":
        r = export(Path(a.out).resolve(), a.with_transcripts, a.with_workspace)
        print(f"已匯出 {r['files']} 個檔（{r['bytes'] / 1e6:.1f} MB）→ {r['out']}")
        print("憑證沒有帶（.env、token、登入檔）：在新電腦重新登入 Claude Code／Codex、重建 .env。")
    else:
        r = import_bundle(Path(a.bundle), dry_run=a.dry_run, force=a.force)
        print(json.dumps(r, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
