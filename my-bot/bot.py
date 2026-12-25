import os
import subprocess
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("TELEGRAM_BOT_TOKEN not set (expected in my-bot/.env)")
ALLOWED_USER_ID = 7067957913  # Replace with your numeric Telegram ID

PROJECT_DIR = "/home/ubuntu/Local-AI-Trading-Agent"
TRADING_SERVICE = "trading-bot"  # Change this to your trading agent's systemd service name

admin_filter = filters.User(user_id=ALLOWED_USER_ID)


def run_cmd(cmd: str, cwd: str = PROJECT_DIR, timeout: int = 30) -> str:
    try:
        res = subprocess.run(
            cmd,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = (res.stdout + res.stderr).strip()
        if not output:
            output = f"(Done — exit code {res.returncode})"
        # Telegram caps single messages at 4096 characters
        return output[-3800:]
    except subprocess.TimeoutExpired:
        return f"Command timed out after {timeout}s."
    except Exception as e:
        return f"Error: {e}"


async def send_code_block(update: Update, text: str):
    await update.message.reply_text(f"```\n{text}\n```", parse_mode="Markdown")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    help_text = (
        "EC2 Control Panel Ready\n\n"
        "System & Inspection:\n"
        "/inspect - CPU, RAM, Disk, and Uptime\n"
        "/ps - Top running Python/Node processes\n"
        "/services - List active systemd services\n\n"
        "Trading Agent Control:\n"
        "/status - Check trading service status\n"
        "/start_agent - Start trading service\n"
        "/stop_agent - Stop trading service\n"
        "/restart_agent - Restart trading service\n"
        "/logs [lines] - View recent logs (default 30)\n"
        "/pull - git pull latest code in Local-AI-Trading-Agent\n\n"
    )
    await update.message.reply_text(help_text)


async def inspect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmd = (
        "echo '--- UPTIME ---' && uptime -p && "
        "echo '--- MEMORY ---' && free -h | awk 'NR<=2' && "
        "echo '--- DISK ---' && df -h / | awk 'NR<=2'"
    )
    await send_code_block(update, run_cmd(cmd))


async def ps_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmd = "ps aux | grep -E 'python|node' | grep -v grep"
    await send_code_block(update, run_cmd(cmd))


async def services_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmd = "systemctl list-units --type=service --state=running --no-pager | head -n 25"
    await send_code_block(update, run_cmd(cmd))


async def agent_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    out = run_cmd(f"sudo systemctl status {TRADING_SERVICE} --no-pager -n 10")
    await send_code_block(update, out)


async def agent_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    out = run_cmd(f"sudo systemctl start {TRADING_SERVICE} && sudo systemctl is-active {TRADING_SERVICE}")
    await send_code_block(update, f"Start {TRADING_SERVICE}: {out}")


async def agent_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    out = run_cmd(f"sudo systemctl stop {TRADING_SERVICE} && sudo systemctl is-active {TRADING_SERVICE}")
    await send_code_block(update, f"Stop {TRADING_SERVICE}: {out}")


async def agent_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    out = run_cmd(f"sudo systemctl restart {TRADING_SERVICE} && sudo systemctl is-active {TRADING_SERVICE}")
    await send_code_block(update, f"Restart {TRADING_SERVICE}: {out}")


async def agent_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = context.args[0] if context.args and context.args[0].isdigit() else "30"
    out = run_cmd(f"sudo journalctl -u {TRADING_SERVICE} -n {lines} --no-pager")
    await send_code_block(update, out)


async def git_pull(update: Update, context: ContextTypes.DEFAULT_TYPE):
    out = run_cmd("git status -s && git pull", cwd=PROJECT_DIR)
    await send_code_block(update, out)


async def unauthorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Silently ignore or log unauthorized users
    print(f"Blocked unauthorized access from user ID: {update.effective_user.id}")


app = (
    ApplicationBuilder()
    .token(TOKEN)
    .connect_timeout(30)
    .read_timeout(30)
    .build()
)

# Admin-only command handlers
app.add_handler(CommandHandler("start", start, filters=admin_filter))
app.add_handler(CommandHandler("help", start, filters=admin_filter))
app.add_handler(CommandHandler("inspect", inspect, filters=admin_filter))
app.add_handler(CommandHandler("ps", ps_cmd, filters=admin_filter))
app.add_handler(CommandHandler("services", services_cmd, filters=admin_filter))
app.add_handler(CommandHandler("status", agent_status, filters=admin_filter))
app.add_handler(CommandHandler("start_agent", agent_start, filters=admin_filter))
app.add_handler(CommandHandler("stop_agent", agent_stop, filters=admin_filter))
app.add_handler(CommandHandler("restart_agent", agent_restart, filters=admin_filter))
app.add_handler(CommandHandler("logs", agent_logs, filters=admin_filter))
app.add_handler(CommandHandler("pull", git_pull, filters=admin_filter))

# Catch-all for anyone else
app.add_handler(MessageHandler(filters.ALL, unauthorized))

print("EC2 Control Bot is running...")
app.run_polling()
