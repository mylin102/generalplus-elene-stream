# Generalplus `elene` USB 行車記錄器逆向與串流工具

針對凌通（Generalplus）方案 USB 車機行車記錄器（VID:PID `1b3f:8301`、`Generic HD video`、`uCarDvr.apk`）的協定逆向筆記、免驅動 MJPEG HTTP 串流工具，以及「偽裝隨身碟讀檔」與「工業相機標準驅動」的架構比較。

---

## 1. 逆向分析結論

將此類 USB 行車記錄器插入電腦後，裝置**不會**以標準 UVC（USB Video Class）攝影機出現，而是偽裝成一支虛擬 FAT32 隨身碟（例如 `/Volumes/NO NAME`），內含 `uCarDvr.apk` 與一個虛擬串流檔案 `elene`。

### `elene` 串流檔案協定
- **固定位移（Fixed Offset 0）**：裝置永遠將最新一幀寫在 `elene` 的 **Offset 0**，**不是**環形緩衝區（Ring Buffer）；讀取非零位移只會回傳全 `0`。
- **必須繞過作業系統快取（Uncached Read）**：若使用一般 buffered I/O，OS 的 Page Cache 會持續回傳同一張舊圖。
  - **macOS**：`fcntl(fd, F_NOCACHE, 1)` + `os.pread(fd, size, 0)`
  - **Linux**：`os.O_DIRECT` + Page-aligned buffer（`mmap` + `os.readv`）
- **封包結構（16-byte Header + JPEG Payload）**：
  - 前 16 bytes 為 4 個 Little-Endian `uint32`（`<4I`）：
    - `hdr[0]`：該幀封包總長度（例如 `28276` bytes，隨畫面複雜度浮動）
    - `hdr[3]`：單調遞增的 Frame Counter（可用來去重，避免重複推送同一幀）
  - 第 17 byte 起（搜尋 `0xFF 0xD8 0xFF` 至 `0xFF 0xD9`）即為完整的 `1280×720` JFIF JPEG 影像，實測讀取延遲約 ~15ms/幀。
- **音訊與光學特性**：
  - 無 USB Audio Class（UAC）麥克風介面，`elene` 串流內亦無交錯音訊資料。
  - 鏡頭為定焦無限遠（近拍約 15cm 會糊，中遠距離清晰）。

### `elene` 控制與校時協定（從 `uCarDvr.apk` / `libidvr.so` 逆向並實測驗證）
透過將 **512-byte 對齊**的指令封包以無快取方式寫回 `elene` 的 **Offset 0**（`O_RDWR` + `F_NOCACHE`/`O_DIRECT`），即可控制行車記錄器：

| Offset | 型別 | 內容 |
| :--- | :--- | :--- |
| `0..1` | `uint16` | Magic `0xAA55`（Little-Endian `55 AA`） |
| `2..3` | `uint16` | `cmd_id`（校時為 `0x0013`） |
| `4..5` | `uint16` | `param`（校時為 `0x0000`） |
| `6..7` | `uint16` | `length`（payload 長度，校時為 `6`） |
| `8..9` | `uint16` | `0x0000`（保留） |
| `10..15` | `uint8[6]` | 校時 payload：`[year - 2000, month, day, hour, minute, second]`（其餘補 `0x00` 至 512 bytes） |

實測送出 `0x0013` 後，畫面左下角時間浮水印立即從預設 `2025/03/28` 更新為本機系統時間。

---

## 2. 為什麼要這樣做？以及與「工業相機標準驅動」的比較

### 為什麼車機行車記錄器要用「偽裝隨身碟讀檔案」？
這是**早期 Android 車機生態逼出來的繞道設計（hack）**：
- 許多平價 Android 車機的 Kernel 閹割了 UVC 驅動，或 App 無法取得 `/dev/video*` 與 USB Host 權限。
- 但所有車機都會自動掛載 USB 隨身碟，一般 App 只要有儲存空間權限就能 `open()` 讀檔取圖、寫檔下指令，還能順便把 `uCarDvr.apk` 放在虛擬磁碟裡讓車主直接安裝。

### 工業相機（Driver）vs 偽裝隨身碟讀檔（Mass Storage Hack）

現代工業相機（Machine Vision）主流採用 **USB3 Vision (U3V)**、**GigE Vision (GEV)**、**CoaXPress (CXP)**，搭配統一的 **GenICam** 協定與專屬驅動（如 Basler Pylon、FLIR Spinnaker 或開源 `Aravis`）。

| 比較項目 | 工業相機（USB3 Vision / GigE Vision + Driver） | 偽裝隨身碟讀檔案（Mass Storage Hack） |
| :--- | :--- | :--- |
| **資料路徑** | 驅動直接 **DMA / Zero-copy** 寫入記憶體，繞過檔案系統 | OS VFS → FAT32 檔案系統 → SCSI/BOT 區塊層 → USB，多繞數層 |
| **延遲與同步** | 極低延遲、抖動小；支援**硬體觸發（Hardware Trigger）**、GPIO 閃光燈連動、PTP 微秒級多機同步 | 延遲不穩定，靠輪詢（Polling）抓圖，無法精準觸發與多機同步 |
| **畫質與頻寬** | 無壓縮 **RAW / Bayer / 12~16-bit**，頻寬 400 MB/s ~ 數 GB/s | 受限 USB 2.0 與模擬開銷，僅能傳壓縮後的 **MJPEG** |
| **可靠性與除錯** | 明確的掉幀計數、封包重傳（Resend）、CRC 校驗、斷線自動重連 | OS 會快取（需 `F_NOCACHE`/`O_DIRECT` 繞過）；背景索引（Spotlight/縮圖）可能干擾韌體 |
| **參數控制** | 標準化（GenICam XML），可逐幀微調曝光微秒數、Gain、ROI | 私有非標準協定（寫特定檔名或 LBA 磁區），外部難以精細控制 |
| **部署門檻** | 需安裝驅動 / SDK（工控機一次部署即可長跑） | **零驅動**，連權限受限的封閉系統只要能掛載隨身碟即可讀取 |

### 實務選型結論
- **工業 AOI / 產線檢測 / 機器視覺**：需要不掉幀、微秒級硬體觸發、無壓縮原始畫質與 7×24 穩定度，必然採用 **USB3 Vision / GigE Vision 驅動架構**。
- **一般免驅動視訊 / 邊緣 AI 辨識**：正規免驅動應選 **UVC（USB Video Class）**，使用 OS 內建驅動走標準串流通道，不會受檔案系統快取干擾。
- **偽裝隨身碟（`elene`）**：僅適合低成本車機生態或 DIY 廢物利用，不適合對穩定度與時間精度有要求的工業場景。

---

## 3. 快速使用：`elene_mjpeg.py`

零外部相依（僅使用 Python 3 標準函式庫），啟動後提供網頁預覽、MJPEG 串流與單張快照。

### macOS（Apple Silicon 建議使用 E-Core 執行）
```bash
# 啟動串流並在開機時自動同步行車記錄器時間
taskpolicy -c background python3 elene_mjpeg.py \
  --path "/Volumes/NO NAME/elene" \
  --port 8090 \
  --fps 20 \
  --sync-time

# 僅同步 RTC 時間後結束
taskpolicy -c background python3 elene_mjpeg.py --sync-time-only
```

### Linux
```bash
python3 elene_mjpeg.py \
  --path "/media/$USER/NO NAME/elene" \
  --port 8090 \
  --fps 20
```

### 端點說明
- `http://localhost:8090/`：即時預覽頁面
- `http://localhost:8090/stream.mjpg`：MJPEG 串流（可直接給 OpenCV / VLC / Home Assistant 讀取）
- `http://localhost:8090/snapshot.jpg`：即時單張 JPEG 快照
