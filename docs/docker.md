# Docker 部署與從 tmux 切換

## 第一次安裝

1. 在儲存庫根目錄複製 `.env Example` 為 `.env`（已有就沿用），填入 Discord 憑證及要用的模型供應商金鑰。建立 Compose 要用的外部網路（預設 `docker network create pigpig-net`，已存在就略過；若設定了 `LLM_NETWORK`，使用該名稱）。
2. 如果 `configs/` 尚未建立或是空的，先把 `base_configs/` 的**全部內容**複製進去，包括子目錄。以下指令只會在目的地為空時複製：

    ```sh
    if mkdir -p configs && entries=$(ls -A configs) && [ -z "$entries" ]; then
      cp -a base_configs/. configs/
    fi
    ```

    已有設定時不要覆蓋。請先對照 `base_configs/`，只補缺少的預設檔和子目錄。不要只建立 `configs/memory.yaml`：資料夾一旦非空，容器就不會自動補齊 `base.yaml`、`llm.yaml` 或提示詞。Compose 固定讀取掛載的 `./configs`，不使用 `.env` 裡另外指定的 `CONFIG_ROOT`。
3. 在 `configs/llm.yaml` 設定聊天模型及優先順序。再到 `configs/memory.yaml` 選擇記憶模式：
    - **不用長期記憶：** 在 `configs/memory.yaml` 設 `enabled: false`。仍需設定聊天模型；不用另外架 Qdrant 或設定記憶用的 embedding。
    - **使用預設的 Qdrant 記憶：** 先讓 bot 容器能連到 Qdrant。若兩者都在 Docker，把 Qdrant 接上同一個外部網路，將 `qdrant_url` 指向它的容器名稱，例如 `http://qdrant:6333`，不要填 `localhost`。依所選的 embedding provider 設定模型和金鑰；使用預設 Google embedding 時填 `GOOGLE_API_KEY`。Qdrant 若要求 API key，再填 `VECTOR_STORE_API_KEY`。
4. 跑 `docker compose up -d --build`，用 `docker compose ps` 與 `docker compose logs -f bot` 確認啟動狀態。從主機另開 `http://localhost:8000/` 確認儀表板有回應，再測一則 Discord 回覆；若已啟用記憶，再測一次寫入與查詢。

建立外部網路不會啟動 Qdrant、Ollama 或 vLLM；Compose 只管理 PigPig 的 bot 容器。`procedural_cache_ttl` 控制程序內快取多久刷新，不是對話資料的保存期限。

## 架構
- `Dockerfile`：python:3.11-slim + ffmpeg、libopus、chromium/chromium-driver。不含 torch（用 `--build-arg INSTALL_TORCH=1` 才安裝，僅 `embedding_provider: huggingface` 需要）。
- `compose.yml`：單一 `bot` 服務，`restart: unless-stopped`（主機重開、當機、自動更新後結束都會自動拉起）。
- Volume：`./data`、`./configs`、`./logs`；秘密只放主機的 `.env`（`chmod 600`），以 `env_file` 傳入。
- 儀表板埠 8000（依 `configs/base.yaml` 的 `dashboard.port`）。

## Qdrant / Ollama / vLLM（已是 docker）
bot 透過外部網路 `pigpig-net`（可用 `LLM_NETWORK` 改名）與它們互通：
```bash
docker network create pigpig-net
docker network connect pigpig-net <qdrant容器> ; docker network connect pigpig-net <ollama容器> ; docker network connect pigpig-net <vllm容器>
```
然後把 `configs/memory.yaml`、`configs/llm.yaml` 中的 `localhost`/`127.0.0.1` 改成容器名稱，例如 `qdrant_url: http://qdrant:6333`、`ollama_url: http://ollama:11434`、`vllm_url: http://vllm:8181`。bot 本身不需要 GPU，GPU 由各自的容器保留。

## Discord 內自動更新（容器模式）
`PIGPIG_DOCKER=1` 時，更新流程不變（下載 release → 備份 → 覆蓋 `/app` 程式碼，`data/`、`configs/`、`logs/` 受保護），差別只在最後：進程直接結束，由 restart policy 重新啟動，新進程就載入更新後的程式碼。
取捨：
- 更新後的程式碼存在容器可寫層，**重啟會保留，但 `docker compose up -d --build`（重建容器）會回到映像內的程式碼**。所以手動 rebuild 前請先 `git pull` 到想要的版本。
- 新版若新增 pip 依賴，自動更新不會安裝，需要 rebuild 映像。
- 回滾：`docker compose up -d --force-recreate` 並用舊 tag 的映像（`PIGPIG_TAG=3.6.0`）。資料庫是 volume，回滾不會還原；更新前先備份 `data/`。

## 切換步驟（tmux → Docker）
1. `git pull`（jules），`cp ".env Example" .env` 或沿用舊 `.env`；把現有 `data/`、設定複製成 `./data`、`./configs`（若要用全新設定，依上方「第一次安裝」先複製完整預設檔）。
2. 改 `configs/*.yaml` 內的服務位址（見上），建立 `pigpig-net` 並連接現有容器。
3. `docker compose build`，確認成功。
4. 停掉 tmux 的 bot（同一個 token 不能同時跑兩份），`docker compose up -d`。
5. 看 `docker compose logs -f bot`；測音樂、吃什麼、儀表板、記憶。
6. 有問題：`docker compose down`，重開 tmux，兩邊共用同一份 `data/` 可立即回退。
7. 穩定後 `systemctl enable docker`（確保開機自動啟動），移除 tmux 與舊重啟腳本。

## 注意
- `data/` 擁有者要與容器使用者（root）可互通；用 root 跑最簡單。
- Chrome 需要 `shm_size`；程式已使用 `--no-sandbox`。
- 修改 Dockerfile 後 CI 沒有 build 檢查；請在主機上實際 `docker compose build` 驗證。
