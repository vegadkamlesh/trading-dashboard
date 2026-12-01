"""Install the isolated remote access services while public ingress is closed."""
from __future__ import annotations

import argparse
import base64
import io
import ipaddress
import shlex
import sys
import time
import zipfile
from datetime import datetime, time as wall_time
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3

HERE = Path(__file__).resolve().parent
SOURCE_FILES = (
    "remote-setup.sh",
    "remote-cert-check.sh",
    "remote-cert-requirements.txt",
    "remote-nginx.conf",
    "remote-https.conf",
    "remote-oauth2-proxy.cfg",
    "remote-cloudwatch.json",
    "trading-remote-oauth.service",
    "trading-remote-nginx.service",
    "trading-remote-cert.service",
    "trading-remote-cert.timer",
)


def source_package() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in SOURCE_FILES:
            archive.writestr(name, (HERE / name).read_bytes().replace(b"\r\n", b"\n"))
    return output.getvalue()


def ensure_off_hours(now: datetime) -> None:
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if local.weekday() < 5 and wall_time(8, 0) <= local.time() < wall_time(16, 30):
        raise RuntimeError("Remote installation is blocked during the weekday trading window.")


def print_output(content: str, stream) -> None:
    encoding = stream.encoding or "utf-8"
    print(content.encode(encoding, errors="backslashreplace").decode(encoding), file=stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="trading-deploy")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--stack", default="trading-dashboard")
    args = parser.parse_args()
    ensure_off_hours(datetime.now(ZoneInfo("Asia/Kolkata")))

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    cf = session.client("cloudformation")
    base = cf.describe_stacks(StackName=args.stack)["Stacks"][0]
    remote = cf.describe_stacks(StackName=f"{args.stack}-remote")["Stacks"][0]
    remote_params = {p["ParameterKey"]: p["ParameterValue"] for p in remote["Parameters"]}
    if remote_params.get("AllowHttp") != "false" or remote_params.get("AllowHttps") != "false":
        raise RuntimeError("Both public ingress rules must be closed before installation.")
    base_outputs = {o["OutputKey"]: o["OutputValue"] for o in base["Outputs"]}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in remote["Outputs"]}
    resources = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in cf.describe_stack_resources(StackName=args.stack)["StackResources"]
    }
    ec2 = session.client("ec2")
    group = ec2.describe_security_groups(GroupIds=[resources["SecurityGroup"]])["SecurityGroups"][0]
    if group["IpPermissions"]:
        raise RuntimeError("Expected the existing security group to have no inbound rules.")
    instance_id = resources["DashboardInstance"]
    instance = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
    if instance["State"]["Name"] != "running":
        raise RuntimeError("The existing server must already be running and reachable by SSM.")
    primary = next(n for n in instance["NetworkInterfaces"] if n["Attachment"]["DeviceIndex"] == 0)
    public_ip = str(ipaddress.IPv4Address(base_outputs["StaticOutboundIp"]))
    if primary.get("Association", {}).get("PublicIp") != public_ip:
        raise RuntimeError("Primary Elastic IP does not match the existing trading stack.")
    private_ip = str(ipaddress.IPv4Address(primary["PrivateIpAddress"]))
    environment = {
        "PUBLIC_IP": public_ip,
        "PRIVATE_IP": private_ip,
        "REGION": args.region,
        "USER_POOL_ID": outputs["UserPoolId"],
        "CLIENT_ID": outputs["ClientId"],
        "LOGIN_DOMAIN": outputs["LoginDomain"],
        "SYSTEM_LOG_GROUP": resources["SystemLogGroup"],
        "SECRET_PARAMETER": f"/{args.stack}-remote/oidc-client",
    }
    encoded = base64.b64encode(source_package()).decode("ascii")
    exports = "\n".join(f"export {name}={shlex.quote(value)}" for name, value in environment.items())
    script = f"""set -eu
install -d -m 0755 /opt/trading-remote/source
printf '%s' '{encoded}' | base64 -d > /run/trading-remote-source.zip
unzip -oq /run/trading-remote-source.zip -d /opt/trading-remote/source
rm -f -- /run/trading-remote-source.zip
cd /opt/trading-remote/source
{exports}
bash ./remote-setup.sh
"""
    ssm = session.client("ssm")
    command_id = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script], "executionTimeout": ["900"]},
    )["Command"]["CommandId"]
    print("Installing isolated remote services; public ingress remains closed.", flush=True)
    deadline = time.monotonic() + 960
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            result = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if result["Status"] in ("Pending", "InProgress", "Delayed"):
            continue
        print_output(result.get("StandardOutputContent", ""), sys.stdout)
        print_output(result.get("StandardErrorContent", ""), sys.stderr)
        if result["Status"] != "Success":
            raise RuntimeError(f"Remote installation failed: {result['Status']}")
        return
    raise TimeoutError("Remote installation did not finish; inspect the SSM command before retrying.")


if __name__ == "__main__":
    main()
