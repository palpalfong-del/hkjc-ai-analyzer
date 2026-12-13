# 香港賽馬 AI 統一分析器 v4.5-fixed（ST 統一強化版 × 聰明錢落飛追蹤）

> v4.5-fixed（2026-12-13）：修復輕磅欄位、Python venue、黃金包廂 A+3／跑法標籤三個 bug；文件規則以資格旗標／組單規則落地（雙燈等為手動標記）；六環彩預設 $120/12 注可調預算。詳見 model lab 修復報告。離線單檔 `hkjc_ai_analyzer_v4_2_1.html` 已同步為 v4.5-fixed 內容（檔名保留兼容）。

本專案整合 **ST 統一強化版評分引擎**、**三層聰明錢落飛追蹤**、**過關智能風控濾網（自動過濾五班及 2000m+ 大長途）** 與 **驗證版 $40 六環彩（4 單膽 ＋ 2 防爆冷雙膽）**，並支援三種使用模式：

1. **☁️ GitHub Pages ＋ GitHub Actions（免開電腦、手機開網址即用）**
2. **🖥️ 本機伺服器（`python3 hkjc_server.py` 一鍵即時抓取馬會最新賠率）**
3. **📴 純離線單檔 HTML（直接用手機／電腦開啟 `hkjc_ai_analyzer_v4_2_1.html`）**

---

## 一、快速部署到 GitHub Pages（5 分鐘完成）

### 步驟 1：推送本資料夾到你的 GitHub 儲存庫
在 GitHub 建立一個新的 **Public** 儲存庫（例如 `hkjc-ai-analyzer`），然後在本資料夾執行：

```bash
git remote add origin https://github.com/<你的GitHub帳號>/hkjc-ai-analyzer.git
git branch -M main
git push -u origin main
```

### 步驟 2：啟用 GitHub Pages
1. 打開儲存庫的 **Settings → Pages**
2. **Build and deployment → Source** 選擇 **Deploy from a branch**
3. Branch 選擇 **`main`**、資料夾選擇 **`/ (root)`**，點擊 **Save**
4. 約 1–2 分鐘後即可於 `https://<你的GitHub帳號>.github.io/hkjc-ai-analyzer/` 打開分析系統（手機可「加入主畫面」當 App 使用！）

### 步驟 3：確認 GitHub Actions 寫入權限（自動更新賽事必須）
1. 打開 **Settings → Actions → General**
2. 拉至底部 **Workflow permissions**，確認勾選 **Read and write permissions** 並按 **Save**
3. 打開上方 **Actions → HKJC Auto Fetch → Run workflow** 即可立即手動測試抓一次最新賽事！

---

## 二、GitHub Actions 自動排程時間表（香港時間 HKT）

`.github/workflows/hkjc-auto-fetch.yml` 已預設以下兩階段排程：

| 階段 | 排程時間（香港時間 HKT） | 執行動作 |
|---|---|---|
| **階段一（早盤基準）** | 逢星期二、五、六 `20:30` | 自動抓取官方排位與早盤賠率，並儲存 `data/baseline_<賽日>.json` 鎖定基準 |
| **階段二（日賽臨場）** | 逢星期六、日 `11:45` 及 `12:15` | 抓取最新獨贏／位置賠率，自動對比早盤基準並更新 `data/latest.json` 觸發落飛雷達 |
| **階段二（夜賽臨場）** | 逢星期三 `18:15` 及 `18:45` | 抓取跑馬地夜賽最新賠率，自動對比早盤基準並更新落飛雷達 |
| **手動即時重抓** | 隨時（GitHub Actions → Run workflow） | 可自選階段（`1` / `2` / `0`）、指定日期或場地（`ST` / `HV`） |

> 開啟 GitHub Pages 網址時，系統會自動讀取 `./data/latest.json`；若排程剛更新完畢，按頂部 **「☁️ 更新最新賽日」** 即可即時重載最新賠率與落飛雷達。閘前 5 分鐘見馬會 App 急跌，可直接按每匹馬旁的 **「🔥 臨場落飛 (+14分)」** 即時重算過關與六環彩。

---

## 三、本機即時抓取模式（免裝任何套件）

僅需 Python 3（無需 `pip install`）：

```bash
# 啟動本機分析器伺服器（預設 http://127.0.0.1:8787/）
python3 hkjc_server.py

# 或直接於命令行執行單次抓取
python3 hkjc_server.py --fetch --stage 1   # 階段一：抓取並鎖早盤基準
python3 hkjc_server.py --fetch --stage 2   # 階段二：抓取並比對隔夜落飛
```

---

## 四、檔案結構

```text
hkjc-ai-analyzer/
├── index.html                           # GitHub Pages 入口（自動偵測雲端 latest.json / 本機 server / 離線模式）
├── hkjc_ai_analyzer_v4_2_1.html         # 相同內容之離線單檔版
├── hkjc_server.py                       # 零依賴 Python 3 馬會官方排位＋GraphQL 賠率抓取器及本機伺服器
├── data/
│   ├── latest.json                      # 最新自動抓取賽事數據（由 GitHub Actions 或本機更新）
│   └── baseline_<VENUE>_<DATE>.json     # 階段一早盤基準快照（開盤後自動產生）
├── .github/workflows/
│   └── hkjc-auto-fetch.yml              # GitHub Actions 兩階段自動排程工作流
└── README.md
```
