"""Simplified Chinese tools messages."""

MESSAGES = {
    "tools.compact_context.label": "请求上下文压缩",
    "tools.file_changes.label": "跨文件修改",
    "tools.file_changes.description": "按顺序修改普通文件。每项提供 op 和 path，edit 还需 edits，create 需要 content，"
    "move 需要尚不存在的 destination，delete 会删除文件。执行前检查权限。编辑回执给出替换次数，以及模糊匹配的原文行号。"
    "中途失败会保留已完成的操作，重试时仅提交尚未完成的修改。",
    "tools.agent_list.label": "列出子代理",
    "tools.history_search.label": "搜索对话",
    "tools.history_read.label": "读取对话消息",
    "tools.agent_send.label": "向子 Agent 追加指令",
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
