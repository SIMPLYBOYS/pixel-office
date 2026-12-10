# 辦公室搬家：匯出／匯入

把辦公室的狀態搬到另一台電腦（或備份到雲端儲存）。工具：`backend/tools/office_transfer.py`，只用 Python 標準函式庫。

## 怎麼用

在舊電腦（`backend/` 底下）：

```bash
python tools/office_transfer.py export                     # 只帶核心，幾 MB
python tools/office_transfer.py export --with-transcripts  # 加 Claude Code／Codex 的對話紀錄（回溯、技能反思、接續對話要用；數百 MB）
python tools/office_transfer.py export --with-workspace    # 加員工工作區的全部產出（日報、帳本）
```

在新電腦：先 clone 兩個 repo、照 README 設好 `backend/.env`（`OFFICE_WORKSPACES`、`COGITO_WORKSPACE`、`CLAUDE_CONFIG_DIR` 指到這台的位置），**停著橋**，然後：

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

## 驗收

**第一層：同一台，只看不寫**

```bash
python tools/office_transfer.py export --out ~/po-export.tar.gz
python tools/office_transfer.py import ~/po-export.tar.gz --dry-run   # 應該是 "overwrite": 0
```

**第二層：同一台模擬新電腦**：先停 8123 的橋，用環境變數把所有位置指到一個空目錄：

```bash
N=~/po-newmac
export OFFICE_TEAM_DIR=$N/team OFFICE_STATE=$N/state.json OFFICE_AUDIT_DIR=$N/audit
export OFFICE_WORKSPACES=$N/workspaces COGITO_WORKSPACE=$N/ws CLAUDE_CONFIG_DIR=$N/claude-office OFFICE_CODEX_HOME=$N/codex
python tools/office_transfer.py import ~/po-export.tar.gz            # 應印出「audit：完整，N 筆」
OFFICE_MODE=projection .venv/bin/uvicorn main:app --port 8124        # 同一個終端機
```

打開 `http://127.0.0.1:8124/shell/`，對照原本的辦公室檢查：

- 任務卡都在，點開內容完整。
- 檔案卡上的常駐許可、驗收意見、🧠 記憶則數一樣。
- 📈 班表效率、⏳ 等你這兩個面板的數字一樣。
- 稽核面板顯示鏈完整。
- `grep -c "<舊 repo 所在目錄>" $N/state.json` 結果是 0。

接著做三項反向測試：

1. 再匯一次，不應覆蓋任何檔。
2. 改 `$N/team` 裡任一檔再匯入，應被拒絕並要求加 `--force`；加了 `--force` 之後，應先產生 `pre-import-backup-*.tar.gz`。
3. 竄改匯出檔內容再匯入，應顯示校驗碼不符，而且一個檔都沒寫。

收尾：關掉 8124 和這個終端機，重啟 8123，刪掉 `$N`。

**第三層：真的第二台電腦**。照上面「怎麼用」做完，派一件小任務給一位員工，確認三件事：

- 他會引用自己以前的記憶。
- 他用得到已核准的常駐許可，不會再為同一個指令問你。
- 他手上的憑證都是在新電腦重新登入的。

## 同一台電腦上搬員工工作目錄（relocate）

舊版的員工住在 cogito 的 `workspace/channels/` 底下：重新 clone 或清掉 cogito 的 workspace，員工的產出、技能、看板會一起消失；員工也會自動吃到 cogito repo 的 `.mcp.json` 和 `.claude/skills`。搬到辦公室自己的位置：

```bash
# 停掉 8123 的橋和 cogito，然後在 backend/ 底下
python tools/office_transfer.py relocate ~/PixelOffice/workspaces --dry-run   # 先看會改幾個檔、幾個 worktree
python tools/office_transfer.py relocate ~/PixelOffice/workspaces
```

它做的事：

- 整個目錄 rename（同一顆磁碟上是瞬間、無損的）：`.bak`、二進位檔、`node_modules` 都在。export／import 刻意不帶這些，所以同機搬家不走那條路。
- 指向舊位置的路徑全換成新位置：狀態檔、團隊設定、員工記憶、員工 profile 的 settings 與 MCP 環境變數、Claude Code 對話紀錄（連資料夾名稱的編碼一起換，接續對話才接得上）、Codex 對話、cogito 的 session 與 `.claw`、工作目錄裡的文字檔。
- 綁 repo 的 worktree 用 `git worktree repair` 接回主 repo。
- 改兩份 `.env`：辦公室的設定 `OFFICE_WORKSPACES`、`COGITO_WORKSPACE`，並註解掉舊的 `COGITO_CHANNELS`；cogito 的設定 `COGITO_OFFICE_CHANNELS`。
- 先把會被改寫的檔和兩份 `.env` 打包成 `pre-relocate-backup-*.tar.gz`，放在狀態檔旁邊。
- **不動**：稽核帳本（hash 鏈）、cogito 共享根的東西（具名 agent、共用記憶、技能）。

想搬回去，就再跑一次 `relocate`，指向原本的位置。新位置不能在 `~/.pixel-office` 底下：那裡有橋的 token，員工的沙箱讀不到。

## 上雲

匯出檔可以放到你自己的私有儲存當備份（它不含憑證，但含人設、帳本、記憶：請當成私人資料）。讓整個辦公室在雲端「執行」是另一件事——員工靠本機的 Claude Code／Codex 登入與沙箱、橋只接受本機連線——不在這份工具的範圍。
