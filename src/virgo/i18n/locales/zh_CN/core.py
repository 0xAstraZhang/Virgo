"""Language selection and shared UI messages."""

MESSAGES = {
    "core.agent.aborted": "用户已中止",
    "core.agent.hook_failed": "工具调用钩子执行失败：{error}",
    "core.agent.invalid_args": "参数无效：\n{errors}",
    "core.agent.invalid_json": "工具参数不是有效的 JSON 对象，请重新调用。",
    "core.agent.length_continue": "上次回复因达到输出 token 上限而中断。请从中断处继续，直接调用所需工具或简明地补全回答，避免重复已有文字或推理。",
    "core.agent.length_continue_empty": "上次回复在给出可见答案前已达到输出 token 上限。请直接调用所需工具或给出简明回答，避免重复推理。",
    "core.agent.length_smaller_step": "恢复尝试仍未产生可见文字或工具调用。请选一个能用现有工具验证的小步骤，等待工具返回结果。"
    "如果工具帮不上忙，请用一句话给出已有的部分答案或指出缺少的信息。",
    "core.agent.operation_aborted": "操作已中止。",
    "core.agent.permission_failed": "执行权限检查失败：{error}",
    "core.agent.result_hook_failed": "工具结果钩子执行失败：{error}",
    "core.agent.search_paused": "[搜索连续续接三次后已暂停。发送新消息可继续。]",
    "core.agent.truncated_arguments": "响应达到输出 token 上限，工具参数可能不完整。请重新调用，并将大段内容拆分为较小步骤。",
    "core.agent.turn_limit": "[已停止：达到 {turns} 轮上限。]",
    "core.agent.unknown_tool": "未知工具：{name}。可用工具：{tools}",
    "language.description": "查看或切换界面语言",
    "language.usage": "用法：/language [{languages}]",
    "language.current": "当前语言：{language}。{usage}",
    "language.changed": "语言已切换为{language}，并保存为默认设置；重启时项目和运行参数中的设置优先。",
    "language.invalid": "不支持的语言：{value}。{usage}",
    "language.busy": "智能体正在运行，完成后才能切换语言。",
    "language.save_failed": "无法保存偏好设置，语言未更改：{error}",
    "common.unavailable": "不可用",
    "sandbox.host_execution": "Host · 宿主操作系统权限",
}
