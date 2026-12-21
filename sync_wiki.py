"""兼容旧版调用路径的同步入口，实际逻辑已迁移至 core.syncer。"""

from core.syncer import main

if __name__ == "__main__":
    raise SystemExit(main())
