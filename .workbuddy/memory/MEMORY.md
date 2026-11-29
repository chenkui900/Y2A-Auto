# Y2A-Auto 项目长期备忘

## 服务重启规范（用户明确要求，必须遵守）
- 需要重启服务时，**必须**先暂停下载调度、暂停上传调度，等待当前活动任务（采集信息/翻译/下载/上传）全部结束后再停止旧进程重启；新进程健康检查通过后恢复两个调度开关。
- 不要直接 taskkill 了事。使用脚本：`python scripts/graceful_restart.py`（完整流程含暂停→排空→重启→恢复）；`--dry-run` 只演练不重启。超时上限由环境变量 GRACEFUL_TIMEOUT_SECONDS 控制（默认 3600s）。
- 启动命令必须用干净环境：去除 NODE_OPTIONS/PYTHONPATH/PYTHONSTARTUP，PATH 注入 C:\Users\chenkui\tools\deno（否则 yt-dlp n challenge 失败）。脚本已内置。

## 运行要点
- 服务：Flask，端口 5300，Python 3.12（C:\Program Files\Python\Python312）；DB：db/tasks.db；监控库：db/youtube_monitor.db。
- 上传限流治理：406/429/21186 均可重试+冷却（见 modules/bilibili_uploader.py）；全局最小投稿间隔 12s。
- 下载背压：ready_for_upload >= 10 自动暂停新下载、< 5 自动恢复（modules/task_manager.py，阈值环境变量 DOWNLOAD_READY_BACKPRESSURE_HIGH/LOW）。
- 合集自动化：监控配置名 = B 站合集名，上传成功自动加入（modules/bilibili_season.py，开关 BILIBILI_SEASON_ENABLED）。
