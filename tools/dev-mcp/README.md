# ReelDeal dev bridge (optional, for development only)

A tiny MCP server that lets an AI coding assistant (for example Claude Desktop) run commands on
this PC and, optionally, on a second Linux machine over SSH while you develop ReelDeal. ReelDeal
itself does not need it.

It is a single dependency-free Node script. No npm install, no service, nothing in the registry.

| Tool | Runs where | As whom |
|---|---|---|
| `win_run`, `job_start target=win` | PowerShell 7 on this PC | You, never elevated. Anything needing admin pops UAC on your screen. |
| `ubai_run`, `job_start target=ubai` | bash on a Linux box, via an `ssh` host alias (default `ubai`, override with `DEVMCP_SSH_HOST`) | The SSH user. Non-interactive: sudo password prompts fail instead of hanging. |
| `job_status`, `job_list`, `job_kill` | | Watch or stop background work. Killing a remote job also kills its remote process group. |

Every command is logged to `.devlog\commands.log` in the project folder. Background job output goes to `.devlog\jobs\`.

## Turn it on

1. Open `%APPDATA%\Claude\claude_desktop_config.json`.
2. Add this inside `"mcpServers": { ... }`, with the path to your own clone:

```json
    "reeldeal-dev": {
      "command": "C:\\Program Files\\nodejs\\node.exe",
      "args": ["C:\\path\\to\\reeldeal\\tools\\dev-mcp\\server.mjs"],
      "env": { "DEVMCP_SSH_HOST": "my-linux-box" }
    },
```

3. Fully quit Claude (tray icon, then Quit, not just closing the window) and reopen it.

## Turn it off

Delete that block and restart Claude. Nothing else to uninstall.

## Needs

- Node.js 18 or newer.
- For the remote tools only: `ssh <host>` working from PowerShell without a password prompt (key or ssh-agent).
