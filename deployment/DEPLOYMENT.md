# EC2 Deployment Guide

## Architecture

The trading bot runs as a systemd service on an AWS EC2 instance, polling every 5 minutes for closed candles.

## Prerequisites

1. AWS Account with EC2 access
2. Ubuntu 22.04 LTS instance (t3.micro or larger)
3. Delta Exchange API credentials (paper mode first)

## Step 1: Launch EC2 Instance

```bash
aws ec2 run-instances \
  --image-id ami-0c2b80d6895b9af56 \
  --instance-type t3.micro \
  --key-name your-key-pair \
  --security-group-ids sg-xxxxxxxxx \
  --subnet-id subnet-xxxxxxxxx \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=trading-bot}]'
```

## Step 2: Configure Security Group

Open ports:
- 22 (SSH) - from your IP only
- 53 (DNS) - needed for API resolution

## Step 3: SSH and Setup Instance

```bash
ssh -i your-key.pem ubuntu@<INSTANCE_IP>

# Update system
sudo apt update && sudo apt upgrade -y

# Install Python 3.11+
sudo apt install -y python3 python3-pip python3-venv

# Install git
sudo apt install -y git

# Create bot user
sudo adduser --disabled-password --gecos '' botuser
sudo usermod -aG sudo botuser
```

## Step 4: Deploy Bot Code

```bash
sudo -u botuser -H bash
cd ~
git clone https://github.com/yourusername/trading-bot.git
cd trading-bot
```

## Step 5: Create Virtual Environment

```bash
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## Step 6: Configure Environment

```bash
cp bot/.env.example .env
nano .env
```

Configure these key variables:
- `TRADING_MODE=PAPER` (start with paper mode)
- `DRY_RUN=true`
- `API_KEY` and `API_SECRET` from Delta Exchange
- `DEFAULT_LOT_SIZE=10` (adjust for your risk appetite)

## Step 7: Set Up Logs Directory

```bash
mkdir -p /var/log/trading-bot
sudo chown botuser:botuser /var/log/trading-bot
```

## Step 8: Install Systemd Service

```bash
sudo cp deployment/trading-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable trading-bot
sudo systemctl start trading-bot
```

## Step 9: Verify Operation

```bash
# Check status
sudo systemctl status trading-bot

# View logs
sudo journalctl -u trading-bot -f

# Check state file location
cat /home/botuser/trading-bot/state.json
```

## Testing Procedure

### 1. Paper Mode (Dry Run)
- Set `TRADING_MODE=PAPER` and `DRY_RUN=true`
- Monitor logs to confirm no real trades
- Verify positions would open at correct levels

### 2. Live Paper Mode
- Set `TRADING_MODE=PAPER` (Delta's paper trading)
- Verify actual order placement via API
- Monitor P&L in Delta Exchange dashboard

### 3. Live Mode (Risk Note)
- Set `TRADING_MODE=LIVE` and `DRY_RUN=false`
- **Start with small positions**
- Monitor closely for first 48 hours

## Monitoring

### Health Check Script

Create `/home/botuser/trading-bot/health_check.py`:

```python
#!/usr/bin/env python3
import requests
import json
from datetime import datetime

state_file = '/home/botuser/trading-bot/state.json'
with open(state_file) as f:
    state = json.load(f)

print(f"Bot started: {state.get('bot_start_time', 'unknown')}")
print(f"Trades today: {state.get('daily_trades', 0)}/{state.get('max_trades_per_day', 'N/A')}")
print(f"Position count: {state.get('position_count', 0)}")
```

### AWS CloudWatch Integration

Add to systemd service:

```ini
Environment="AWS_REGION=us-east-1"
Environment="CLOUDWATCH_LOG_GROUP=/trading/bot"
```

Use awslogs agent to forward journalctl output.

## Troubleshooting

### Bot Won't Start

```bash
sudo journalctl -u trading-bot -n 50 --no-pager
```

### No Orders Placed

1. Check `TRADING_MODE` is not DRY_RUN
2. Verify `api_key` and `api_secret` in `.env`
3. Check session is active (09:00-23:30 IST)
4. Verify recovery window elapsed (45 min after session start)

### Connection Errors

```bash
curl -s https://api.india.delta.exchange/v2/products/1
```

## Security Notes

- Never commit `.env` file to repository
- Rotate API keys monthly
- Consider IAM role with restricted S3 access for state file backup
- Enable MFA on AWS root account
- Use IAM user with minimal permissions for EC2 operations