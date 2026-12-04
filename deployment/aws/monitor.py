"""Check dashboard availability and apply daily tokens in always-on mode.

Always-on day: EC2 is stopped 06:00-08:30 IST (daily fresh boot), the 18:00 Dhan token refresh is
applied with a backend restart at 18:05 (retries 18:35/19:05/19:35 only if the refresh was late).
"""

import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

from market_holidays import is_trading_holiday

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MORNING_STOP, MORNING_START = 6 * 60, 8 * 60 + 30          # always-on: EC2 off 06:00-08:30 IST
TOKEN_APPLY_START, TOKEN_APPLY_END = 18 * 60 + 5, 19 * 60 + 45


def expected_state(now: datetime) -> str:
    mode = os.environ.get("RUNTIME_MODE", "scheduled")
    minute = now.hour * 60 + now.minute
    if mode == "always-on":
        if MORNING_STOP - 5 <= minute < MORNING_STOP + 10 or MORNING_START <= minute < MORNING_START + 15:
            return "grace"
        if MORNING_STOP <= minute < MORNING_START:
            return "stopped"
        return "running"
    if mode != "scheduled":
        raise ValueError(f"Unknown runtime mode: {mode}")
    if now.weekday() >= 5 or is_trading_holiday(now.date()):
        return "stopped"
    if 9 * 60 + 10 <= minute < 16 * 60:
        return "running"
    if 8 * 60 + 55 <= minute < 9 * 60 + 10 or 16 * 60 <= minute < 16 * 60 + 15:
        return "grace"
    return "stopped"


def dashboard_healthy(ssm, instance_id: str) -> bool:
    try:
        command = ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            TimeoutSeconds=30,
            Parameters={
                "commands": [
                    "set -e",
                    "systemctl is-active --quiet trading-dashboard.service",
                    "systemctl is-active --quiet nginx.service",
                    "systemctl is-active --quiet amazon-cloudwatch-agent.service",
                    "curl -fsS --max-time 3 http://127.0.0.1:8080/api/health > /dev/null",
                ],
                "executionTimeout": ["15"],
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("InvalidInstanceId", "TargetNotConnected"):
            logger.warning("Scheduled host is not reachable by Systems Manager")
            return False
        raise
    command_id = command["Command"]["CommandId"]
    for _ in range(10):
        try:
            result = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvocationDoesNotExist":
                raise
        else:
            state = result["Status"]
            if state == "Success":
                return True
            if state not in ("Pending", "InProgress", "Delayed"):
                logger.warning("Scheduled local health check failed: %s", state)
                return False
        time.sleep(2)
    logger.warning("Scheduled local health check timed out")
    return False


def availability(ec2, ssm, instance_id: str, now: datetime) -> bool:
    expected = expected_state(now)
    if expected == "grace":
        return True
    reservations = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    instances = [instance for reservation in reservations for instance in reservation["Instances"]]
    if len(instances) != 1:
        logger.error("Expected EC2 instance not found")
        return False
    actual = instances[0]["State"]["Name"]
    if actual != expected:
        logger.warning("Expected EC2 state %s, observed %s", expected, actual)
        return False
    return expected != "running" or dashboard_healthy(ssm, instance_id)


TOKEN_APPLY_COMMAND = r"""set -eu
exec 9>/run/trading-dashboard-token-apply.lock
flock -w 10 9
clock=$(TZ=Asia/Kolkata date +%H%M)
if test "$clock" -lt 1805 || test "$clock" -ge 1945; then
    echo "Refusing token maintenance outside 18:05-19:45 IST" >&2
    exit 1
fi
systemctl is-active --quiet trading-dashboard.service
set -a
. /etc/trading-dashboard/dhan-sync.env
set +a
: "${DHAN_PARAMETER:?Dhan parameter is not configured}"
: "${AWS_REGION:?AWS region is not configured}"
modified=$(aws ssm get-parameter --region "$AWS_REGION" --name "$DHAN_PARAMETER" --query Parameter.LastModifiedDate --output text)
minimum=$(TZ=Asia/Kolkata date -d "$(TZ=Asia/Kolkata date +%F) 17:55:00" +%s)
if test "$(date -d "$modified" +%s)" -lt "$minimum"; then
    if test "$clock" -lt 1935; then
        echo "Dhan credentials not refreshed yet; the next 30-minute attempt will apply them"
        exit 0
    fi
    echo "Dhan credentials were not refreshed today; refusing backend restart" >&2
    exit 1
fi
install -d -m 0700 -o root -g root /var/lib/trading-maintenance
marker=/var/lib/trading-maintenance/dhan-token-applied
if test -f "$marker" && test "$(cat "$marker")" = "$modified"; then
    curl -fsS --max-time 3 http://127.0.0.1:8080/api/health >/dev/null
    echo "Today's Dhan credentials were already applied; backend is healthy"
    exit 0
fi
/usr/bin/python3.11 /opt/trading/aws/sync_dhan_env.py
systemctl restart trading-dashboard.service
for attempt in $(seq 1 30); do
    if systemctl is-active --quiet trading-dashboard.service &&
       curl -fsS --max-time 3 http://127.0.0.1:8080/api/health >/dev/null; then
        printf '%s\n' "$modified" > "$marker"
        echo "Dhan credentials applied; backend health check passed"
        exit 0
    fi
    sleep 2
done
echo "Backend failed its post-token-refresh health check" >&2
exit 1
"""


def apply_daily_tokens(ssm, instance_id: str, now: datetime) -> None:
    if os.environ.get("RUNTIME_MODE") != "always-on":
        raise RuntimeError("Daily token application requires always-on mode")
    if not TOKEN_APPLY_START <= now.hour * 60 + now.minute < TOKEN_APPLY_END:
        raise RuntimeError("Refusing token maintenance outside 18:05-19:45 IST")
    command = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        TimeoutSeconds=30,
        Comment="Apply daily Dhan tokens and verify backend health",
        Parameters={"commands": [TOKEN_APPLY_COMMAND], "executionTimeout": ["150"]},
    )
    command_id = command["Command"]["CommandId"]
    ssm.get_waiter("command_executed").wait(
        CommandId=command_id, InstanceId=instance_id,
        WaiterConfig={"Delay": 3, "MaxAttempts": 55},
    )
    logger.info("Daily Dhan token application and backend health check succeeded")


def handler(event, _context):
    instance_id = os.environ["INSTANCE_ID"]
    if isinstance(event, dict) and "action" in event:
        if event["action"] != "apply-dhan-tokens":
            raise ValueError("Unknown monitor action")
        apply_daily_tokens(
            boto3.client("ssm"), instance_id, datetime.now(ZoneInfo("Asia/Kolkata")),
        )
        return
    healthy = availability(
        boto3.client("ec2"),
        boto3.client("ssm"),
        instance_id,
        datetime.now(ZoneInfo("Asia/Kolkata")),
    )
    boto3.client("cloudwatch").put_metric_data(
        Namespace="TradingDashboard",
        MetricData=[
            {
                "MetricName": "ScheduledAvailability",
                "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                "Value": 1.0 if healthy else 0.0,
                "Unit": "Count",
            }
        ],
    )
    logger.info("Scheduled availability check: %s", "OK" if healthy else "FAILED")
