# 辦公室搬家：匯出／匯入

把辦公室的狀態搬到另一台電腦（或備份到雲端儲存）。工具：`backend/tools/office_transfer.py`，只用 Python 標準函式庫。

## 怎麼用

在舊電腦（`backend/` 底下）：

```bash
python tools/office_transfer.py export                     # 只帶核心，幾 MB
python tools/office_transfer.py export --with-transcripts  # 加 Claude Code／Codex 的對話紀錄（回溯、技能反思、接續對話要用；數百 MB）
python tools/office_transfer.py export --with-workspace    # 加員工工作區的全部產出（日報、帳本）
```

在新電腦：先 clone 兩個 repo、照 README 設好 `backend/.env`（`COGITO_CHANNELS`、`CLAUDE_CONFIG_DIR` 指到這台的位置），**停著橋**，然後：

```bash
python tools/office_transfer.py import 檔名.tar.gz --dry-run   # 先看：會寫幾個檔、會不會蓋到東西
python tools/office_transfer.py import 檔名.tar.gz
```

最後在新電腦重新登入 Claude Code（員工的 profile）、Codex、NotebookLM，重裝員工的 MCP（`tools/office_mcp_setup.sh`），再啟動橋。

## 帶了什麼

| 部分 | 內容 | 預設 |
|---|---|---|
| 團隊 `backend/team/` | 人設、常駐許可、驗收意見、班表、技能提案 | ✅ |
| 狀態檔 | 任務卡、生活模擬的記憶與關係、模型選擇、對話接續資訊 | ✅ |
| 稽核帳本 | 原樣（hash 鏈），匯入後驗整條鏈 | ✅ |
| 員工記憶 | `CLAUDE_CONFIG_DIR/memory/<代號>/` | ✅ |
| 員工 profile 設定 | `settings.json`（權限、hook） | ✅ |
| 已採用的技能 | 各員工工作區的 `.claude/skills/` | ✅ |
| cogito | workspace 的 `.claw/`（記憶、技能；traces 不帶） | ✅ |
| 對話紀錄 | Claude Code `projects/`、Codex `sessions/` | `--with-transcripts` |
| 工作區產出 | 員工頻道目錄的檔案（綁 repo 的 worktree 一律不帶） | `--with-workspace` |

**一律不帶**：`.env`、token、各種登入檔（`auth.json`、`.credentials.json`）、`.claude.json`（帳號資料與 MCP 的 env）、私鑰、`*.bak`。

## 保證

- **換機器的路徑**：檔案內容與檔名裡的本機路徑，匯出時換成代號、匯入時換成新機器的；Claude Code 拿路徑當資料夾名稱的編碼也一起換。使用者名稱、目錄結構不同都可以。
- **完整性**：每個檔附 sha256，匯入前全部驗過——一個不對就整包不寫。
- **不默默蓋掉**：目的地已有內容不同的檔，要加 `--force`，而且會先把會被蓋掉的打包成 `pre-import-backup-*.tar.gz`（放在狀態檔旁邊）。
- **橋要停著**：橋每兩秒存一次狀態，會把匯入的蓋掉；偵測到 8123 在跑就不匯入。
- 匯出檔權限 600；`pixel-office-export-*.tar.gz` 與 `pre-import-backup-*.tar.gz` 在 `.gitignore` 裡——裡面有人設、帳本、記憶，絕不進公開 repo。

## 上雲

匯出檔可以放到你自己的私有儲存當備份（它不含憑證，但含人設、帳本、記憶：請當成私人資料）。讓整個辦公室在雲端「執行」是另一件事——員工靠本機的 Claude Code／Codex 登入與沙箱、橋只接受本機連線——不在這份工具的範圍。
