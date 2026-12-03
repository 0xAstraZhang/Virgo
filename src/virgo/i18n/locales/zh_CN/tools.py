"""Simplified Chinese tools messages."""

MESSAGES = {
    "tools.agent_wait.label": "等待子代理",
    "tools.agent_wait.description": "等待子代理并交付答复，答复共用 50 KiB 预算。等待期间完成的任务由回执消费完成通知。默认 all 模式下省略 timeout 会将结果列为打印模式交付所需。仅查看状态可用批量 job_output。子代理提问或用户输入可提前结束等待。",
    "tools.agent_wait.parameters.properties.job_ids.description": "使用 agent 回执中的 job_id，每次可等待 1 到 64 个作业。",
    "tools.agent_wait.parameters.properties.timeout.description": "单次等待秒数（0–600，默认 600）。all 模式下省略 timeout 时，所选结果是打印模式交付所需。显式指定 timeout 可限时检查进度，超时后任务继续运行。",
    "tools.agent_wait.parameters.properties.mode.description": "all（默认）等待列出的全部作业；any 在至少一个作业结束时返回。失败或取消也属于终态。",
    "tools.compact_context.label": "请求上下文压缩",
    "tools.file_changes.label": "跨文件修改",
    "tools.file_changes.description": "多文件有序修改、独占创建、移动或删除普通文件时使用。单文件局部替换用 edit，整文件写入用 write。每项提供 op 和 path，edit 还需 edits，create 需要 content，"
    "move 需要尚不存在的 destination，delete 会删除文件。执行前检查权限。编辑回执列出替换次数、原文行号和变更示例。"
    "根据 failed_index 修正失败项，从 retry_from_index 重试（索引从 0 开始）。出现 partial_move 时，先检查两个路径并处理已发布的目标，再继续下一项。",
    "tools.agent_list.label": "列出子代理",
    "tools.history_search.parameters.properties.agent_id.description": "省略时访问本代理的历史。主代理可指定 agent_list 列出的子代理，子代理只可读取自身历史。",
    "tools.history_search.label": "搜索对话",
    "tools.history_read.parameters.properties.agent_id.description": "省略时访问本代理的历史。主代理可指定 agent_list 列出的子代理，子代理只可读取自身历史。",
    "tools.history_read.parameters.properties.scope.description": "conversation 读取用户或助手的原文，tool_results 读取工具回执，tool_calls 逐行读取调用的名称、ID 和参数。省略时读取消息或回执原文。",
    "tools.history_read.label": "读取对话消息",
    "tools.agent_send.label": "向代理发送消息",
    "tools.job_input.label": "向进程发送输入",
    "tools.job_list.label": "列出后台任务",
    "tools.todo_write.label": "待办清单",
    "tools.shell.none_available": "没有可用的受支持 Shell；请安装 PowerShell 7 或 Bash，然后使用 /shell。",
    "tools.shell.powershell_version": "PowerShell 需要 Windows PowerShell 5.1 或 PowerShell 7 及以上版本。",
    "tools.shell.probe_failed_details": "Shell 不可用: "
    "{executable}（{reason}；exit_code={code}；stdout={stdout}；stderr={stderr}）",
    "tools.shell.probe_failed_error": "Shell 不可用: {executable}（{type}）",
    "tools.shell.probe_truncated": " [已截断]",
    "tools.shell.pwsh_version": "pwsh 需要 PowerShell 7 或更高版本。",
    "tools.shell.unavailable": "Shell 不可用: {value}",
    "tools.shell.unknown_version": "无法识别版本",
    "tools.shell.unsupported": "不支持 Shell {value!r}；支持: {supported}",
    "tools.shell.version_probe_failed": "版本探测失败",
    "tools.shell.wsl": "WSL Bash 启动器不是本机 Shell；请选择 Git Bash 或 PowerShell。",
}
