# 接入
1. 阅读 AGENTS.md 和项目交接卡。
2. 运行 `python scripts/wake_sync_check.py --workspace .`，检查黄色状态。
3. 运行 `python scripts/skill_sync.py --dry-run --target <目录>`，确认技能差异。
4. 阅读 models/roles.yaml 和 models/models.example.yaml；P2 使用本地白名单，离线只排队。
5. 任何接入模型、远程同步、归档均需先确认授权和存储范围。
