"""
安全控制模組

負責權限驗證、備份管理和回滾機制。
"""

import os
import json
import shutil
import tempfile
from addons.logging import get_logger
import discord
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from dotenv import load_dotenv
from function import func
import asyncio

# module-level logger
log = get_logger(server_id="Bot", source=__name__)
logger = log

# Top-level items that updates and rollbacks must preserve.
USER_DATA_ITEMS = ("data", "logs", "configs", ".git", ".env")


def _remove_path(path: str) -> None:
    """Remove an existing file, symlink or directory."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _replace_path(source: str, target: str) -> None:
    """Replace a path after copying its replacement into a unique sibling directory.

    Args:
        source: File or directory to copy.
        target: Destination to replace.

    Raises:
        OSError: Copying or swapping the item failed.
    """
    target = os.path.normpath(target)
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=f".{os.path.basename(target)}.restore_", dir=parent)
    staged, previous = os.path.join(work, "new"), os.path.join(work, "old")
    swapped = False
    try:
        if os.path.isdir(source) and not os.path.islink(source):
            shutil.copytree(source, staged, symlinks=True)
        else:
            shutil.copy2(source, staged, follow_symlinks=False)

        if os.path.lexists(target):
            os.rename(target, previous)
            try:
                os.rename(staged, target)
            except OSError:
                os.rename(previous, target)
                raise
        else:
            os.rename(staged, target)
        swapped = True
    finally:
        if not swapped and os.path.lexists(previous):
            log.error("Could not restore the previous item; recovery copy remains at %s", previous)
        else:
            try:
                shutil.rmtree(work)
            except OSError as error:
                log.error("Could not clean up replacement directory %s", work, exception=error, exc_info=True)


class UpdatePermissionChecker:
    """更新權限檢查器"""
    
    def __init__(self):
        """初始化權限檢查器"""
        load_dotenv()
        self.bot_owner_id = int(os.getenv("BOT_OWNER_ID", 0))
        self.logger = get_logger(server_id="Bot", source=__name__)
        
        if self.bot_owner_id == 0:
            self.logger.warning("BOT_OWNER_ID 未設定或無效，更新功能將無法使用")
    
    def check_update_permission(self, user_id: int) -> bool:
        """
        檢查更新權限 - 僅限 Bot 擁有者
        
        Args:
            user_id: 使用者 ID
            
        Returns:
            是否有更新權限
        """
        return user_id == self.bot_owner_id
    
    def check_status_permission(self, interaction: discord.Interaction) -> bool:
        """
        檢查狀態查看權限 - 管理員或擁有者
        
        Args:
            interaction: Discord 互動物件
            
        Returns:
            是否有查看狀態權限
        """
        if not interaction.guild:
            # DM 中只有擁有者可以查看
            return interaction.user.id == self.bot_owner_id
        
        return (interaction.user.guild_permissions.administrator or 
                interaction.user.id == self.bot_owner_id)
    
    def get_bot_owner_id(self) -> int:
        """
        獲取 Bot 擁有者 ID
        
        Returns:
            Bot 擁有者 ID
        """
        return self.bot_owner_id


class BackupManager:
    """備份管理器"""
    
    def __init__(self, backup_dir: str = "data/backups"):
        """
        初始化備份管理器
        
        Args:
            backup_dir: 備份目錄路徑
        """
        self.backup_dir = backup_dir
        self.logger = get_logger(server_id="Bot", source=__name__)
        os.makedirs(backup_dir, exist_ok=True)
    
    def create_backup(self, protected_files: Optional[List[str]] = None) -> str:
        """
        創建當前版本備份
        
        Args:
            protected_files: 需要保護的檔案列表
            
        Returns:
            備份 ID
            
        Raises:
            Exception: 備份過程中的錯誤
        """
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_id = f"backup_{timestamp}"
        backup_path = os.path.join(self.backup_dir, backup_id)
        
        if protected_files is None:
            protected_files = [
                "settings.json",
                ".env",
                "data/schedule/",
                "data/dialogue_history.json",
                "data/channel_configs/",
                "data/user_data/",
                "data/update_logs/",
                "cogs/",
                "gpt/",
                "addons/",
                "bot.py",
                "main.py",
                "function.py",
                "update.py"
            ]
        
        try:
            os.makedirs(backup_path, exist_ok=True)
            
            # 記錄備份資訊
            backup_info = {
                "backup_id": backup_id,
                "timestamp": timestamp,
                "protected_files": protected_files,
                "created_at": datetime.now().isoformat()
            }
            
            backed_up_items = []
            
            for item in protected_files:
                if os.path.exists(item):
                    dest_path = os.path.join(backup_path, item)
                    
                    if os.path.isdir(item):
                        # 備份目錄，但排除備份目錄本身以避免無限遞歸
                        self._backup_directory_safely(item, dest_path, backup_path)
                        backed_up_items.append(f"dir:{item}")
                    else:
                        # 備份檔案
                        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                        shutil.copy2(item, dest_path)
                        backed_up_items.append(f"file:{item}")
                else:
                    self.logger.warning(f"備份項目不存在，跳過: {item}")
            
            backup_info["backed_up_items"] = backed_up_items
            
            # 儲存備份資訊
            info_path = os.path.join(backup_path, "backup_info.json")
            with open(info_path, 'w', encoding='utf-8') as f:
                json.dump(backup_info, f, indent=2, ensure_ascii=False)
            
            self.logger.info(f"備份創建成功: {backup_id}")
            return backup_id
            
        except Exception as e:
            self.logger.error(f"創建備份時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/create_backup"))
            # 清理失敗的備份
            if os.path.exists(backup_path):
                shutil.rmtree(backup_path, ignore_errors=True)
            raise Exception(f"備份創建失敗: {e}")
    
    def _backup_directory_safely(self, source_dir: str, dest_dir: str, backup_root: str) -> None:
        """
        安全地備份目錄，避免備份目錄本身造成無限遞歸
        
        Args:
            source_dir: 來源目錄路徑
            dest_dir: 目標目錄路徑
            backup_root: 備份根目錄路徑
        """
        # 正規化路徑以進行比較
        source_abs = os.path.abspath(source_dir)
        backup_abs = os.path.abspath(self.backup_dir)
        
        # 確保目標目錄存在
        os.makedirs(os.path.dirname(dest_dir), exist_ok=True)
        
        def should_skip_item(item_path: str) -> bool:
            """檢查是否應該跳過該項目"""
            item_abs = os.path.abspath(item_path)
            
            # 跳過備份目錄本身以避免無限遞歸
            if item_abs.startswith(backup_abs):
                return True
            
            # 跳過臨時目錄
            if 'temp' in item_path.lower() or '__pycache__' in item_path:
                return True
                
            return False
        
        try:
            if not os.path.exists(source_dir):
                self.logger.warning(f"來源目錄不存在: {source_dir}")
                return
            
            # 創建目標目錄
            os.makedirs(dest_dir, exist_ok=True)
            
            # 遞歷並複製目錄內容
            for root, dirs, files in os.walk(source_dir):
                # 計算相對路徑
                rel_path = os.path.relpath(root, source_dir)
                if rel_path == '.':
                    target_root = dest_dir
                else:
                    target_root = os.path.join(dest_dir, rel_path)
                
                # 檢查是否應該跳過當前目錄
                if should_skip_item(root):
                    dirs.clear()  # 不遞歸進入此目錄
                    continue
                
                # 創建目標目錄
                os.makedirs(target_root, exist_ok=True)
                
                # 複製檔案
                for file in files:
                    source_file = os.path.join(root, file)
                    target_file = os.path.join(target_root, file)
                    
                    if not should_skip_item(source_file):
                        try:
                            shutil.copy2(source_file, target_file)
                        except Exception as e:
                            self.logger.warning(f"複製檔案失敗 {source_file}: {e}")
                            asyncio.create_task(func.report_error(e, f"addons/update/security.py/_backup_directory_safely/copy/{source_file}"))
                
                # 過濾要遞歸的目錄
                dirs[:] = [d for d in dirs if not should_skip_item(os.path.join(root, d))]
                
        except Exception as e:
            self.logger.error(f"備份目錄時發生錯誤 {source_dir}: {e}")
            asyncio.create_task(func.report_error(e, f"addons/update/security.py/_backup_directory_safely/{source_dir}"))
            raise
    
    def add_items_to_backup(
        self, backup_id: str, items: List[str], new_items: Optional[List[str]] = None
    ) -> None:
        """Record all release items before any installation changes.

        Args:
            backup_id: Identifier of the existing backup.
            items: Existing top-level items that will be replaced.
            new_items: Top-level items absent from the previous installation.

        Raises:
            OSError: A copy or writing the backup manifest failed.
            ValueError: An item is unsafe to replace.
        """
        backup_path = os.path.join(self.backup_dir, backup_id)
        info_path = os.path.join(backup_path, "backup_info.json")
        with open(info_path, 'r', encoding='utf-8') as f:
            backup_info = json.load(f)
        
        for item in items + (new_items or []):
            if item != os.path.basename(item) or self.is_protected_path(item):
                raise ValueError(f"Unsafe update item: {item}")

        added = []
        for item in items:
            dest_path = os.path.join(backup_path, item)
            _replace_path(item, dest_path)
            item_type = "dir" if os.path.isdir(item) and not os.path.islink(item) else "file"
            added.append(f"{item_type}:{item}")

        backup_info["backed_up_items"] = backup_info.get("backed_up_items", []) + added
        backup_info["new_items"] = new_items or []
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=backup_path, delete=False
        ) as manifest:
            staged_manifest = manifest.name
            try:
                json.dump(backup_info, manifest, indent=2, ensure_ascii=False)
                manifest.flush()
                os.replace(staged_manifest, info_path)
            finally:
                if os.path.exists(staged_manifest):
                    os.unlink(staged_manifest)

    def is_protected_path(self, item_path: str) -> bool:
        """Check whether a path may be replaced during an update or rollback.

        Args:
            item_path: Path relative to the installation.

        Returns:
            True for user data, backup ancestors or descendants, and paths outside
            the installation. Both lexical and symlink-resolved paths are checked.
        """
        root = Path.cwd()
        lexical = Path(os.path.abspath(item_path))
        resolved = lexical.resolve()
        protected = [root / item for item in USER_DATA_ITEMS]
        protected.append(Path(os.path.abspath(self.backup_dir)))
        protected += [path.resolve() for path in protected]
        for candidate in (lexical, resolved):
            if not candidate.is_relative_to(root) or candidate == root:
                return True
            top = candidate.relative_to(root).parts[0]
            if top.startswith((".git", ".env")):
                return True
            if any(
                candidate.is_relative_to(path) or path.is_relative_to(candidate)
                for path in protected
            ):
                return True
        return False
    
    def rollback_to_backup(self, backup_id: str) -> bool:
        """Restore a previous release while preserving protected paths.

        Args:
            backup_id: Identifier of the backup to restore.

        Returns:
            True if every eligible release item was restored.
        """
        backup_path = os.path.join(self.backup_dir, backup_id)
        info_path = os.path.join(backup_path, "backup_info.json")
        
        if not os.path.exists(backup_path):
            self.logger.error(f"備份不存在: {backup_id}")
            return False
        
        if not os.path.exists(info_path):
            self.logger.error(f"備份資訊檔案不存在: {backup_id}")
            return False
        
        try:
            # 讀取備份資訊
            with open(info_path, 'r', encoding='utf-8') as f:
                backup_info = json.load(f)
            
            backed_up_items = backup_info.get("backed_up_items", [])
            failed_items = []
            
            for item in backed_up_items:
                item_type, separator, item_path = item.partition(":")
                normalized_item_path = os.path.normpath(item_path)
                if (not separator or item_type not in ("dir", "file") or not item_path.strip()
                        or os.path.isabs(normalized_item_path) or ".." in Path(normalized_item_path).parts):
                    failed_items.append(item)
                    self.logger.error("Invalid backup entry: %s", item)
                    continue

                if self.is_protected_path(normalized_item_path):
                    self.logger.debug("Preserving protected path during rollback: %s", item_path)
                    continue

                try:
                    source_path = os.path.join(backup_path, normalized_item_path)
                    if not os.path.lexists(source_path):
                        raise FileNotFoundError(f"Missing backup item: {item_path}")
                    _replace_path(source_path, normalized_item_path)
                    self.logger.debug("Restored backup item: %s", item_path)
                except Exception as e:
                    # Restoring independent entries is still possible; the overall rollback fails.
                    failed_items.append(item_path)
                    self.logger.error("Failed to restore backup item %s", item_path, exception=e, exc_info=True)

            for item_path in backup_info.get("new_items", []):
                if item_path != os.path.basename(item_path) or self.is_protected_path(item_path):
                    self.logger.error("Unsafe new release item in backup: %s", item_path)
                    failed_items.append(item_path)
                    continue
                try:
                    _remove_path(item_path)
                except OSError as error:
                    failed_items.append(item_path)
                    self.logger.error("Failed to remove new release item %s", item_path, exception=error, exc_info=True)

            if failed_items:
                self.logger.error("Incomplete rollback %s: %s", backup_id, failed_items)
                return False
            
            self.logger.info(f"回滾到備份成功: {backup_id}")
            return True
            
        except Exception as e:
            self.logger.error(f"回滾過程中發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, f"addons/update/security.py/rollback_to_backup/{backup_id}"))
            return False
    
    def list_backups(self) -> List[dict]:
        """
        列出所有可用的備份
        
        Returns:
            備份資訊列表
        """
        backups = []
        
        try:
            if not os.path.exists(self.backup_dir):
                return backups
            
            for backup_name in os.listdir(self.backup_dir):
                backup_path = os.path.join(self.backup_dir, backup_name)
                info_path = os.path.join(backup_path, "backup_info.json")
                
                if os.path.isdir(backup_path) and os.path.exists(info_path):
                    try:
                        with open(info_path, 'r', encoding='utf-8') as f:
                            backup_info = json.load(f)
                        backups.append(backup_info)
                    except Exception as e:
                        self.logger.warning(f"讀取備份資訊失敗 {backup_name}: {e}")
                        asyncio.create_task(func.report_error(e, f"addons/update/security.py/list_backups/read_info/{backup_name}"))
            
            # 按時間排序，最新的在前面
            backups.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
            
        except Exception as e:
            self.logger.error(f"列出備份時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/list_backups"))
        
        return backups
    
    def cleanup_old_backups(self, max_backups: int = 5) -> None:
        """
        清理過期備份
        
        Args:
            max_backups: 最大保留備份數量
        """
        try:
            backups = self.list_backups()
            
            if len(backups) <= max_backups:
                return
            
            # 刪除過期備份
            for backup_info in backups[max_backups:]:
                backup_id = backup_info.get("backup_id")
                if backup_id:
                    backup_path = os.path.join(self.backup_dir, backup_id)
                    if os.path.exists(backup_path):
                        shutil.rmtree(backup_path)
                        self.logger.info(f"已刪除過期備份: {backup_id}")
                        
        except Exception as e:
            self.logger.error(f"清理備份時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/cleanup_old_backups"))
    
    def get_backup_size(self, backup_id: str) -> int:
        """
        獲取備份大小
        
        Args:
            backup_id: 備份 ID
            
        Returns:
            備份大小（bytes）
        """
        backup_path = os.path.join(self.backup_dir, backup_id)
        
        if not os.path.exists(backup_path):
            return 0
        
        total_size = 0
        try:
            for dirpath, dirnames, filenames in os.walk(backup_path):
                for filename in filenames:
                    filepath = os.path.join(dirpath, filename)
                    if os.path.exists(filepath):
                        total_size += os.path.getsize(filepath)
        except Exception as e:
            self.logger.error(f"計算備份大小時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, f"addons/update/security.py/get_backup_size/{backup_id}"))
        
        return total_size


class ConfigProtector:
    """配置檔案保護器"""
    
    def __init__(self):
        """初始化配置保護器"""
        self.logger = get_logger(server_id="Bot", source=__name__)
        self.protected_files = [
            "settings.json", ".env", "data/dialogue_history.json",
            "data/channel_configs/", "data/user_data/", "data/update_config.json"
        ]
    
    def backup_configs(self, backup_path: str) -> bool:
        """
        備份配置檔案
        
        Args:
            backup_path: 備份路徑
            
        Returns:
            備份是否成功
        """
        try:
            os.makedirs(backup_path, exist_ok=True)
            
            for config_file in self.protected_files:
                if os.path.exists(config_file):
                    dest_path = os.path.join(backup_path, config_file)
                    
                    if os.path.isdir(config_file):
                        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                        shutil.copytree(config_file, dest_path, dirs_exist_ok=True)
                    else:
                        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                        shutil.copy2(config_file, dest_path)
            
            return True
            
        except Exception as e:
            self.logger.error(f"備份配置檔案時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/backup_configs"))
            return False
    
    def restore_configs(self, backup_path: str) -> bool:
        """
        恢復配置檔案
        
        Args:
            backup_path: 備份路徑
            
        Returns:
            恢復是否成功
        """
        try:
            for config_file in self.protected_files:
                source_path = os.path.join(backup_path, config_file)
                
                if os.path.exists(source_path):
                    _replace_path(source_path, config_file)
            
            return True
            
        except Exception as e:
            self.logger.error(f"恢復配置檔案時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/restore_configs"))
            return False
    
    def verify_configs(self) -> bool:
        """
        驗證配置檔案完整性
        
        Returns:
            驗證是否通過
        """
        try:
            # settings.json 已不再使用，Docker 也沒有 .env（改用環境變數），
            # 因此不檢查檔案是否存在，只驗證存在的 JSON 檔案格式
            json_files = ["settings.json", "data/update_config.json"]
            
            for file_path in json_files:
                if os.path.exists(file_path):
                    try:
                        with open(file_path, 'r', encoding='utf-8') as f:
                            json.load(f)
                    except json.JSONDecodeError as e:
                        self.logger.error(f"JSON 檔案格式錯誤 {file_path}: {e}")
                        asyncio.create_task(func.report_error(e, f"addons/update/security.py/verify_configs/json_decode/{file_path}"))
                        return False
            
            return True
            
        except Exception as e:
            self.logger.error(f"驗證配置檔案時發生錯誤: {e}")
            asyncio.create_task(func.report_error(e, "addons/update/security.py/verify_configs"))
            return False
