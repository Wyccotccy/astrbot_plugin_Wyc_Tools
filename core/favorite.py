import json
import os
from pathlib import Path

from astrbot.api import logger


class FavoriteManager:
    """
    收藏夹管理器（单实例）

    职责：
    - 管理收藏数据的内存态
    - 负责持久化（JSON）
    - 提供原子级 CRUD 接口
    """

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path

        # name -> url
        self._favorites: dict[str, str] = {}

        self._load()

    # ─────────────────────────────
    # 内部 I/O
    # ─────────────────────────────

    def _load(self) -> None:
        """加载收藏数据（失败时回退为空）"""
        if not self.file_path.exists():
            self._save()
            return

        try:
            with self.file_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    self._favorites = {str(k): str(v) for k, v in data.items()}
                else:
                    logger.error("favorite.json 格式非法，已重置")
                    self._favorites = {}
        except json.JSONDecodeError as e:
            logger.error(f"favorite.json 解析失败: {e}")
            # 损坏文件先改名留底（已存在同名留底则不再覆盖），
            # 否则下次写入会直接覆盖原始数据，无法追溯
            try:
                bak_path = self.file_path.with_name(
                    self.file_path.name + ".bak-corrupt"
                )
                if self.file_path.exists() and not bak_path.exists():
                    os.replace(str(self.file_path), str(bak_path))
                    logger.warning(f"损坏的收藏数据已留底: {bak_path}")
            except Exception:
                pass
            self._favorites = {}
        except Exception as e:
            logger.exception(f"读取 favorite.json 失败: {e}")
            self._favorites = {}

    def _save(self) -> bool:
        """持久化当前收藏数据（原子写：先写临时文件再替换，避免并发写损坏）。

        :return: 是否写入成功。失败时调用方应回滚内存变更，
                 避免「假成功」（内存有、磁盘没有，重启即丢）。
        """
        tmp_path = None
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.file_path.with_suffix(self.file_path.suffix + ".tmp")
            with tmp_path.open("w", encoding="utf-8") as f:
                json.dump(
                    self._favorites,
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp_path), str(self.file_path))
            return True
        except Exception as e:
            logger.exception(f"写入 favorite.json 失败: {e}")
            try:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass
            return False

    # ─────────────────────────────
    # 查询接口（只读）
    # ─────────────────────────────

    def list_names(self) -> list[str]:
        """返回所有收藏名称（保持插入顺序）"""
        return list(self._favorites.keys())

    def get(self, name: str) -> str | None:
        """获取指定收藏的 URL"""
        return self._favorites.get(name)

    def dump(self) -> dict[str, str]:
        """获取收藏夹快照（副本）"""
        return dict(self._favorites)

    def is_empty(self) -> bool:
        return not self._favorites

    # ─────────────────────────────
    # 写操作（原子）
    # ─────────────────────────────

    def add(self, name: str, url: str) -> bool:
        """
        添加收藏

        :return: 是否新增成功（已存在返回 False）
        """
        if name in self._favorites:
            return False

        # 操作前浅拷贝备份：写盘失败时回滚内存，避免假成功（重启丢数据）
        backup = dict(self._favorites)
        self._favorites[name] = url
        if not self._save():
            self._favorites = backup
            return False
        return True

    def remove(self, name: str) -> bool:
        """
        删除收藏

        :return: 是否删除成功
        """
        if name not in self._favorites:
            return False

        # 操作前浅拷贝备份：写盘失败时回滚内存，避免假成功（重启丢数据）
        backup = dict(self._favorites)
        del self._favorites[name]
        if not self._save():
            self._favorites = backup
            return False
        return True

    def clear(self) -> bool:
        """
        清空收藏夹

        :return: 是否执行了清空
        """
        if not self._favorites:
            return False

        # 操作前浅拷贝备份：写盘失败时回滚内存，避免假成功（重启丢数据）
        backup = dict(self._favorites)
        self._favorites.clear()
        if not self._save():
            self._favorites = backup
            return False
        return True
